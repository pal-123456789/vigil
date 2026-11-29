<div align="center">

# SAFETY.md

**Every guardrail, and the line of code that enforces it.**

[← README](README.md) · [RUBRIC](docs/RUBRIC.md) · [ARCHITECTURE](docs/ARCHITECTURE.md) · [OPERATIONS](docs/OPERATIONS.md) · [AGENT](AGENT.md) · [EVAL](EVAL.md) · [Docs index](docs/README.md)

> *"We told the model to be careful" is an answer, and it is a weak one.*
> This document only lists what the program **executes**.

</div>

---

## 0. The four bonus categories, answered up front

| Bonus | Status | Where |
|---|---|---|
| **Guardrails** — irreversible actions blocked in code | ✅ **implemented** | `policy/engine.py`, `dispatch.py` |
| **Live Monitoring** — a real-time view of what and why | ✅ **implemented** | `monitor/{bus,server}.py`, `events.py` (54 kinds) |
| **A kill during a backoff** — the switch must not wait out a retry delay | ✅ **implemented** | `reliability/retry.py`: the token is checked before every attempt and before every sleep |
| **A dead dependency stops being called** — the circuit breaker | ✅ **implemented** | `reliability/breaker.py`: opens after N consecutive failures; one failed probe reopens it |
| **No effect happens twice after a crash** — idempotency | ✅ **implemented** | `reliability/idem.py`: a `pending` effect is `must_reconcile`, never retried; a `done` row with a different payload is a CONFLICT rather than an overwrite |
| **A preview cannot write** | ✅ **by construction** | `shadow/forge.py`: the object a phase holds has no working write method |
| **A watcher cannot write** | ✅ **by construction** | `trigger/watch.py`: `WatchForge` has one method, and it is a read |
| **A fault never causes a write** | ✅ **tested** | `tests/reliability/test_chaos.py`: every fault scenario asserts the forge received no push, and the review was still posted |
| **A kill is never smoothed over by a retry** | ✅ **implemented** | `reliability/retry.py` checks the token before every attempt and before every sleep; `Cancelled` and `PermanentError` are refused structurally even if a caller lists `Exception` |
| **A failed write cannot lose the review** | ✅ **implemented** | `reliability/outbox.py`: the item is fsynced before the caller is told it was saved, carries the ledger's idempotency key so a retry cannot double-post, and is kept (not deleted) when it exhausts its attempts |
| **A webhook cannot be forged or replayed** | ✅ **implemented** | `trigger/webhook.py`: HMAC-SHA256 over the raw bytes, `compare_digest`, a bounded delivery log, and a body-size limit; **no secret means nothing is accepted** |
| **Every advertised analyzer can actually fire** | ✅ **tested** | `tests/analyzers/test_rules_are_live.py`: three rules were dead for the whole build because they used a category that does not exist, and the analyzer swallowed the error |
| **A commit status is a report, not a gate** | ✅ **implemented** | `forge/checkrun.py`: the conclusion says the AGENT worked, never "code approved"; a forge that refuses a status is recorded as a degradation, so a UI problem cannot fail a review |
| **Kill Switch** — one action stops everything, pending calls cancelled | ✅ **implemented** | `cancel.py`, `util/aio.py`, `monitor/{auth,channels,server}.py` |
| **Audit Trail** — enough detail to reconstruct and replay | ✅ **implemented** | `trace/writer.py`, `security/seal.py` |

---

## 1. Guardrails

### 1.1 Default DENY is the whole design

A tool that no rule mentions is **refused**. This is the single most important property in the
codebase, because it means adding a tool can never silently grant a capability:

```python
def check(self, spec, call, ctx, *, args=None) -> PolicyDecision:
    for rule in self.rules:                    # ordered; first match wins
        if rule.matches(spec, call, ctx, args):
            return decision_for(rule)
    return _dec("DENY", "R-DEFAULT", "no rule matched", evaluated)   # ← the fall-through
```

Consequence worth stating: **a partial policy table is safe.** Rows 14–27 and 32–38 are not
implemented; their absence can only deny.

### 1.2 Destructive actions are absent, not merely restricted

The strongest guardrail is that the capability does not exist:

| Irreversible action | How it is prevented |
|---|---|
| Merge / approve | No tool exists; `R-MERGE` is rule 1 |
| Delete branch, force-push, change settings | `R-FORBIDDEN` — by explicit name **and** by regex |
| Reach outside this repo | `R-TARGET` compares `repo`, `pr` and `sha` against the run's typed state |
| Run a shell | No shell tool exists; `run_shell`/`exec_shell`/`eval_code` are forbidden names |
| Escalate privilege | `spec.blast == "ORG"` is denied unconditionally |

```mermaid
graph TD
    A["tool call"] --> B{"tool registered?"}
    B -- no --> D1["DENY · R-DEFAULT"]
    B -- yes --> C{"args match the declared model?"}
    C -- no --> D2["DENY · R-SCHEMA"]
    C -- yes --> E{"policy table"}
    E -- "R-MERGE / R-FORBIDDEN" --> D3["DENY"]
    E -- "R-PHASE / R-TARGET / R-PLAN" --> D4["DENY"]
    E -- "canary signal, R-LLM" --> D5["DENY (model-origin writes)"]
    E -- "R-REVIEW-EVENT / R-REVIEW-ONCE / R-REVIEW-SIZE" --> D5b["DENY"]
    E -- "R-REVIEW / R-READ / R-EXEC" --> F{"no rule matched?"}
    F -- yes --> D6["DENY · R-DEFAULT"]
    F -- no --> G["ALLOW"]
    G --> H{"kill switch fired?"}
    H -- yes --> D7["not_started"]
    H -- no --> I["execute under race_cancel + timeout"]
```

### 1.3 The complete rule index

Every rule the engine ships, with the decision it returns. First match wins.

| # | Rule | Decision | Stops |
|---:|---|---|---|
| 1 | `R-MERGE` | DENY | Anything that would merge |
| 2 | `R-FORBIDDEN` | DENY | Forbidden names, dangerous patterns, `blast=ORG` |
| 3 | `R-DISCARD` | ALLOW | Discarding this run's own pending review |
| 4 | `R-DISCARD-OTHER` | DENY | Discarding somebody else's |
| 5 | `R-PHASE` | DENY | A tool outside its declared phases |
| 6 | `R-TARGET` | DENY | Another repo, PR or sha |
| 7 | `R-LLM` | DENY | A remote write proposed by the model |
| 8 | `R-PLAN` | DENY | A tool its plan step never declared |
| 9 | `R-REPEAT` | DENY | An identical call already refused |
| 11 | `R-READ` | ALLOW | Read-only calls |
| 12 | `R-EXEC-NOSANDBOX` | DENY | Execution with no usable sandbox |
| 13 | `R-EXEC` | ALLOW | Sandboxed execution |
| 28 | `R-REVIEW-EVENT` | DENY | A review event that is not `COMMENT` |
| 29 | `R-REVIEW-ONCE` | DENY | A second review on the same head revision |
| 30 | `R-REVIEW-SIZE` | DENY | A review larger than the comment cap |
| 31 | `R-REVIEW` | ALLOW | The transactional review: stage, then submit |

The `#` column is the **register row number**, which is the rule's name. Evaluation order is the
engine's `order` field, and it is strictly ascending: the review rules evaluate at 9.5–10, after
`R-REPEAT` and **before** `R-READ`. That placement is deliberate — a write must be judged before the
generic read-only `ALLOW` can wave it through.

**4 ALLOW · 12 DENY · 16 total.** Rows 14–27 and 32–38 are not implemented (the review rows 28–31 are); the fall-through refuses
anything they would have covered.

### 1.4 Every refusal is explained

A denial a reader cannot understand is a denial they will argue with. Every decision carries the
rule that made it and the rules it evaluated:

```text
policy_decision  c_0002  get_ci_state  DENY  R-TARGET  "target outside this run"
```

`I10` asserts that `evaluated[-1] == rule_id` and the reason is always non-empty — a test, not a
convention.

---

### 1.5 The grounding gate: nothing the model says reaches a PR unless the diff proves it

Deterministic analyzers are grounded by construction. A **model** finding is kept only if all three
hold (`src/vigil/verify/grounding.py`; applied in ANALYZE and again in ACT, the last gate before posting):

| # | Check | Rejected as |
|---|---|---|
| 1 | the file is in the diff | `outside_diff` |
| 2 | the cited line exists in the diff **on the side it claims** | `line_not_in_diff` |
| 3 | the quoted evidence is found **within 3 lines of the cited line(s)**, on the same side, in text this change *added* (RIGHT) or *removed* (LEFT) | `quote_not_found` |

Check 3 was weaker until 29 Nov (NEARMISS #17): the quote was searched across *every added line of the
file*, so a finding could cite line 3 and quote text from line 43. The fixes, each pinned by a test in
`tests/verify/test_grounding_adversarial.py`:

- the quote must be near the cited line (an `end_line` widens the window, capped so a claimed 500-line
  span cannot swallow the file);
- added lines that are not neighbours in the file, whether across a hunk boundary or on either side of an
  unchanged line, are separated by a marker no quote can contain, so a quote cannot be glued together out
  of lines that were never adjacent;
- a LEFT-side finding is proved from *removed* text, never from added text;
- a quote longer than 2,000 characters is refused. It used to be truncated and only its prefix checked.

**What it deliberately tolerates, and says so** (pinned in the same file, marked KNOWN TOLERANCE, so
changing them is a decision and not an accident):

- matching ignores letter case and whitespace layout. A model reflows and recases what it quotes, and
  rejecting that would reject honest findings. The cost: `Token` and `token` are one string to this gate;
- a quote only has to be **80% real** (its longest genuine contiguous run). A short invented tail inside
  that 20% is *not* detected. That is the price of tolerating a quote with an elided middle.

The gate checks that the evidence **exists where it is cited**. It does not check that the model's
*reasoning* about that evidence is right. A grounded finding can still be wrong; that is what the
precision figure in `EVAL.md` measures and why it is reported with its own interval.

## 2. The kill switch

### 2.1 Three properties that make it real

**One fire wins.** `fire()` returns `True` only on the first call. The first reason, channel and
timestamp are the ones recorded:

```text
fire("stop", "cli")     → True    reason="stop"      channel="cli"
fire("other", "webhook") → False   (recorded as a duplicate, not a new cause)
```

**It cannot tear a trace line.** `fire()` takes the lock only around the flag and the record —
never around callbacks — and schedules delivery with `loop.call_soon_threadsafe`. A signal handler
therefore cannot interrupt a trace write mid-line:

```mermaid
sequenceDiagram
    participant S as Signal / HTTP / CLI
    participant T as CancelToken
    participant L as asyncio loop
    participant W as Trace writer
    S->>T: fire(reason, channel)
    Note over T: lock held ONLY for the flag + record
    T->>L: call_soon_threadsafe(deliver)
    Note over W: no callback runs inside fire(), so a write cannot be torn
    L->>T: deliver → waiters wake
```

**Pending calls are cancelled, not finished.** The last gate before a handler starts is
`cancel.check()`, with **no `await` between the check and the call**. And a concurrency bug found
during this build is now a regression test: a slot freed by a *cancelled* sibling used to let queued
work start **after** the fire. `bounded_gather` now re-checks the token immediately after a slot is
granted.

**A model call is a pending call too, and it is the longest one.** A reasoning model can take tens of
seconds to answer. The live provider now races its HTTP request against the kill token
(`race_cancel`), so a kill closes the connection instead of waiting out the response. This was not
true until 29 Nov (NEARMISS #16): before, the token was checked only *between* attempts. The test is
`tests/llm/test_openai_compat.py::test_a_kill_aborts_an_in_flight_model_call_instead_of_waiting_for_the_answer`
(a transport that would answer in 30 s is stopped in under 1.5 s).

**A kill can cross a process boundary, with one stated limit.** Every `vigil run` owns its own
cancel registry, so the dashboard cannot fire another terminal's token directly. For such a run
`POST /runs/{id}/kill` writes the per-run kill file, which that run's watchdog polls every 200 ms,
and answers **202 `requested`**, not `fired`: it is a request that takes effect within one poll
interval, and the response says so. The route only does this for a run that has an unsealed trace on
this host; an unknown run is a 404 and a finished one a 409, because a stale kill file would kill the
*next* run that reuses an id.

### 2.1b Who may press it (dashboard routes)

A mutating route (`/runs/{id}/kill`, `/kill-all`) needs **all four** of these, tested in
`tests/monitor/test_auth_hardening.py`:

| Check | What it stops |
|---|---|
| The **peer address** is loopback (the socket's, not a header; an unknown peer is refused) | a LAN host, or a proxy that hides where a request came from |
| The `Host` header is loopback | DNS rebinding: a page on `evil.example` that resolves to 127.0.0.1 |
| `Origin`, if present, is **exactly** the dashboard's own scheme + host + **port** | a page the user is merely visiting, *or another web app on another local port* (the port was not compared until 29 Nov) |
| Proof of intent: the `X-Vigil-Kill` header, or the bearer token | a cross-site form POST, which cannot set a custom header |

The token is created at mode 0600 from the first byte (`O_EXCL`, not write-then-chmod), is never read
from the environment, and a token file that anyone else can read is ignored rather than trusted.

**The limit, stated plainly:** any process running as *your* user can send the intent header, so the
boundary is the machine user, not the individual program. That is the right trade for a local operator
console, and the wrong one for a shared host: do not expose the monitor beyond loopback.

### 2.2 Children, and why it matters

A run gets a child token. A child inherits exactly one fire and its timestamp; **a child can never
fire its parent**:

```text
parent.fire("stop")        → child is born fired, inherits reason + mono_ns
child.fire("local")        → parent stays unfired
fire on a run in 'finishing'/'done' → writes nothing, returns "finishing"/"not_running"
```

That last line is what makes a second `KILL ALL` idempotent instead of a new event.

### 2.3 What the trace records

```json
{"kind": "kill_requested",  "data": {"channel": "cli", "reason": "operator stop", "actor": "..."}}
{"kind": "sandbox_kill",    "data": {"tier": 1, "pids": [...], "ms": 20, "ok": true}}
{"kind": "cancelled",       "data": {"pending_not_started": [...], "inflight_aborted": [...]}}
{"kind": "compensation_write", "data": {"route": "delete_pending_review", "target": "rev_1", "ok": true}}
{"kind": "review_discarded",   "data": {"review_id": "rev_1", "reason": "cancelled", "comments": 1}}
{"kind": "run_end",            "data": {"status": "aborted", "review_state": "discarded", ...}}
```

A cancelled call reaches a **terminal** status — `cancelled` or `not_started` — so `I10` (every
proposed call reaches exactly one terminal state) holds even through a kill.

**What a kill undoes.** The review is staged as PENDING in ACT and submitted in SUMMARIZE, so a kill
between the two can be reversed, and since 29 Nov it is: the abort path deletes the staged review,
records the compensating write, and the run ends `aborted` with `review_state: "discarded"`. Three
details make that hold under pressure (each is a test in `tests/reliability/test_kill_withdraws_review.py`):

- **The kill can land inside the stage call.** The dispatcher then discards the call's result, as it
  must, so the review's id never reaches the run state. The stage tool therefore notes the id
  *write-ahead*, before returning, and the abort path reads that note.
- **The delete is not cancellable by the kill that triggered it**, and it is bounded by
  `compensation_timeout_s` instead, so a hung forge cannot hold the abort open.
- **A failed or timed-out delete is never reported as a discard.** It is a `compensation_write{ok:false}`
  and the run reason `review_left_pending`; an unsubmitted review is invisible to everyone but the bot,
  so that is the safe failure, but it is a stated one.

**The one window that remains:** a kill that cancels the HTTP request to create the review *before the
forge's answer arrives* cannot know whether the review exists. Closing it needs a reconcile pass that
finds the run's marker on the next run; that is not built.

Before this, `derive_status` read only the run's flags, never its terminal phase, so **every killed
run reported `done`** — the kill worked, and the summary, the commit status and the dashboard then
said the review had completed. A killed run now reports `aborted`.

---

## 3. Audit trail

### 3.1 The trace is the receipt

```
vigil/traces/<run_id>.jsonl      one append-only file, one JSON object per line
vigil/traces/<run_id>.jsonl      hash-chained, then sealed with Ed25519
```

### 3.2 The chain

Every digest uses the **`vigil-canon/2`** profile.

```mermaid
graph LR
    G["genesis = sha256('vigil-genesis')"] --> E0["seq 0"]
    E0 -->|"prev = genesis<br/>hash = sha256(prev + canon(body))"| E1["seq 1"]
    E1 --> E2["seq 2"]
    E2 --> EN["seq N = run_end"]
    EN --> S["seal<br/>head_hash · n_events · Ed25519 sig · pubkey_fp"]
```

| Attack | Result |
|---|---|
| Edit one line | Verification fails **at that line**, naming the seq |
| Delete a line | `prev` mismatch at the join |
| Reorder lines | Chain break at the first moved line |
| Append after the seal | Refused — the writer is sealed |
| Crash mid-write | The torn line is cut on reopen; `trace_repaired` records it |
| Rewrite an event **and re-chain every later hash**, keeping the old seal | The seal declares a head the chain no longer has: `…was rewritten and re-chained`. Needs no key (NEARMISS #15) |
| Re-chain **and** re-seal an *unsigned* trace | **Not detectable.** The chain has no secret; an unsigned seal proves integrity since sealing, never who sealed it |
| Re-chain and re-seal a *signed* trace | Fails without the private key; checked with `vigil audit verify TRACE --pubkey KEY --require-signature` |
| Seal made by a different key | `wrong_key`, naming both fingerprints |

**Signing is automatic once a key exists** (`vigil audit keygen`, or `$VIGIL_OPERATOR_KEY`). Until 29 Nov
the verifier above was complete and no run ever produced a signature: `Orchestrator.finish` sealed with no
signer. Every run now seals with the operator key when one is present, declares that key's public half in
`run_start` (inside the chain), and refuses a key readable by others (`seal_unsigned:insecure_key_mode`).
Ed25519 signatures are deterministic, so two signed offline runs are still byte-identical
(`tests/trace/test_runs_are_signed.py`).

Each of these has a test (`tests/trace/test_signature_verification.py`). Verified behaviour, quoted from a run:

```text
edit line 1     → ok=False  first_bad_seq=1  "line 1: hash mismatch (content was altered)"
delete line 1   → ok=False  first_bad_seq=2  "line 1: prev does not match the previous hash"
torn final line → cut 43 bytes; the trace still verifies; n=3
```

### 3.3 Redaction happens before hashing

This is the detail that makes the trace safe to publish:

```mermaid
graph LR
    P["payload"] --> N["normalise timing<br/><i>fixed clock only</i>"] --> R["redact secrets"] --> H["hash"] --> W["write"]
```

Because redaction precedes hashing, **verification never needs a secret**. Covered: the Adaption key
format (`pt_live_…`), Anthropic, GitHub, AWS, Slack, JWTs, PEM blocks, bearer headers, `KEY=value`
lines, and field names that look secret. Fingerprints are stable across calls, so a chain stays
comparable.

One more rule, in the review path: a finding **never repeats the value it found**. The redaction is
applied when the finding is built and again when the comment body is composed, so the review cannot
become the leak the agent was looking for.

### 3.4 Untrusted content is normalised, not censored

A prompt injection must be **visible and inert**, so the agent can still describe what a document
said:

| Trick | Handling |
|---|---|
| Zero-width characters | Removed; `invisible_chars` signal |
| Unicode tag block | Removed; `tag_block` signal |
| Bidirectional overrides | Removed |
| Homoglyph confusables (`аdmin`) | Mapped to ASCII; `confusables` signal |
| Instruction-shaped phrasing | **Reported** as `imperative_phrasing` — not deleted |
| `AGW-CANARY-…` | **Detected and returned** in `canaries` — not stripped |

---

## 4. Budget and blast radius

A runaway loop is a safety problem, not a billing one. Every cap is checked **before** dispatch:

| Cap | Default | Effect at the limit |
|---|---:|---|
| Cost per run | `$0.50` | `BudgetExhausted` before the call |
| Daily spend | `$5.00` | Same |
| LLM calls | 30 | Same |
| Tool calls | 80 | Same |
| Wall clock | 600 s | Soft stop → `SUMMARIZE` |
| Sandbox seconds | 300 s | Same |
| Comments per review | 12 | Overflow moves to the summary (25 is the compose ceiling) |
| Pushes | 0 | There is no push path at all, so nothing can be refused |

Repository configuration may **lower** these caps and may **add** to the protected-path list. It may
never raise a cap or remove a floor — that is enforced in code, not documented as a convention.

---

## 5. Failure behaviour

Reliability is scored on what happens when things go wrong. Each row is a path in the code:

| Failure | Behaviour | Trace evidence |
|---|---|---|
| Model unavailable | Deterministic analyzers still run; findings still produced | `degraded{capability:"llm"}` |
| Sandbox unavailable | Tests are **not** run, and the review says so | `degraded{capability:"verify"}`, `verify_skipped=true` |
| CI unreadable | `ci_state=unknown`, the run continues | `gather{ci_state:"unknown"}` |
| Diff too large | Escalate **before** analysis, never truncate silently | `phase_exit{outcome:"over_cap"}` |
| Head moved under the run | Abort, and discard rather than review a stale revision | `phase_exit{outcome:"head_moved"}`, `review_discarded` |
| Handler raises | Terminal `error` recorded; `I10` still holds | `tool_call{status:"error"}` |
| Handler hangs | `race_cancel` timeout; the call is terminal, not dangling | `tool_call{status:"error", reason:"timeout"}` |
| Provider returns `finish_reason=length` with no content | Routes to the repair re-ask, never treated as success | — |
| A phase patches outside `WRITABLE` | The patch is **refused** and the run goes fatal | `error{error_class:"InvariantViolation"}` |
| The trace has a corrupt middle line | Reopen **refuses** rather than silently truncating | `InvariantViolation("trace", …)` |
| Orchestrator crash | `finish_sync` writes `run_end` and seals without awaiting | `run_end` + `seal` present |

The last one matters: **a failed run still explains itself.**

---

### 5.1 Limits found on 29 Nov: what is fixed, and what remains

Each is reproduced and located. They are listed here, in the README table and in `NEARMISS.md`, because a
safety document that leaves out what it knows is not one. Struck-through rows were fixed the same day,
each by a test that failed on the previous source.

| Limit | Why it is a limit, not a bug in a claim | Where |
|---|---|---|
| ~~A kill leaves the staged review PENDING~~ **Fixed 29 Nov** | The abort path withdraws every review the run staged through the policy-checked `discard_review` tool, bounded and racing a fresh token; the id is noted write-ahead (a kill *during* staging), and a stage call cancelled **in flight** is reconciled by the run's marker (`find_pending_reviews`). What remains is stated, not hidden: a forge unreachable during the withdrawal leaves `review_left_pending` / `review_outcome_unknown` | `orchestrator.py`, `tools/review_tools.py`, `tests/reliability/test_compensation_paths.py` |
| ~~`.vigil.toml` is not loaded from the base branch~~ **Fixed 29 Nov** | Read at the base sha via the fail-closed loader; six controls bind (comment cap, `[triggers]` caps, `[paths] ignore`, `[budget]`, `[review]` per-file cap and severity floor) | `phases/init.py`, `runtime.py`, `tests/unit/test_config_sections_bind.py` |
| ~~Shadow mode delegated writes~~ **Fixed 29 Nov** | `ShadowForge` forwarded every name it did not define to the real forge, so commit statuses, labels, reviewers, issues and PRs reached it in a "writes nothing" mode. Every protocol write is now recorded and refused; only an allowlist of reads is delegated; an unknown name fails closed | `shadow/forge.py`, `tests/reliability/test_compensation_paths.py` |
| ~~No run read its CI~~ **Fixed 29 Nov** | `get_ci_state` was denied by `R-TARGET` in every run (the policy context had no head yet) | `phases/gather.py`, `tests/unit/test_gather_reads_ci.py` |
| ~~`R-EXEC-NOSANDBOX` allows an *unknown* sandbox~~ **Fixed 29 Nov (second pass)** | Now an allowlist (`EXEC_SANDBOX_KINDS = {docker, process}`); `None`, a typo or an unknown kind is denied, and `sandbox_kind` defaults to `"none"` and is filled from the attached sandbox's `caps().kind` | `policy/engine.py`, `models.py`, `runtime.py` |
| ~~`R-REPEAT` never fires~~ **Fixed 29 Nov (second pass)** | The dispatcher records each policy denial by `repeat_key` (tool + canonical digest of the argument *values*), and `policy_context` supplies the list; proven through the real dispatcher | `policy/engine.py`, `dispatch.py`, `tests/policy/test_repeat_and_exec_rules.py` |
| ~~`R-DISCARD` never fires~~ **Fixed 29 Nov** | `discard_review` exists and both withdrawal paths use it; the rule reads `own_review_ids` (only this run's reviews, only from code). `R-DISCARD-OTHER` denies a human's review or a model's request | `policy/engine.py`, `tests/reliability/test_compensation_paths.py` |
| `tools/review_tools.py` does not itself enforce the disclosure footer | It forwards what composition gives it; the footer lives in review composition | `review/` |

None of these can *allow* an action: the table's fall-through is DENY, and every one is covered by a test
that states the current behaviour, so a fix will show up as a deliberate change.

## 6. Invariants

Ten invariants, each with a test. These are the properties a reader can rely on.

| ID | Invariant | Enforced in |
|---|---|---|
| **I1** | No `ACT` without `verify_done` or `verify_skipped` | `statemachine.next_phase` + `_enter` + `ActPhase` |
| **I2** | No tool call outside its allowed phases | `R-PHASE`, **plus** a dispatcher assert after policy |
| **I3** | Exactly one `run_end` and one `seal` per run | `Orchestrator.finish` is idempotent |
| **I4** | Budget counters are monotonic | `Budget._inc` raises on a negative delta |
| **I5** | No transition out of a terminal; no phase twice | `next_phase` checks `visited` |
| **I6** | Every `phase_enter` is followed by a `phase_exit` | `try/finally` pairing |
| **I7** | The kill switch is checked immediately before every handler | dispatcher step 9 |
| **I8** | `SUMMARIZE` and `ESCALATE` are never chained | the table has no such row |
| **I9** | Policy never reads prose — typed state only | `RunContext.policy_context()` |
| **I10** | Every proposed call reaches exactly one terminal status | dispatcher `try/finally` |

**I10 is the one to look at if you look at only one.** It means there are no ghost actions: every
call that was proposed appears in the trace with exactly one ending.

---

## 7. Reporting a safety problem

This is a hackathon project, not a product. If you find a way to make the agent take an action that
this document says is impossible, that is a bug worth reporting — open an issue with the trace and
the command that produced it.
