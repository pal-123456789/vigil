<div align="center">

# 🔍 Vigil

**▶ Browse the project as a site: <https://pal-123456789.github.io/vigil/>** — the sealed trace, the
labelled corpus, the ablation table and the tamper bench, without cloning anything. The site recomputes
the trace's 57-event hash chain **in your browser**; a Tamper button breaks one byte and shows the chain
fail. Every number on it carries the command that produced it.


**An autonomous GitHub pull-request reviewer that reviews, proves, and never merges.**

It reads a pull request — a bundled fixture, or a **real one on GitHub** — screens it for prompt
injection, finds defects with deterministic analyzers, asks a model only for findings it can then
**prove against the diff**, runs the tests in a hardened sandbox when one is present, and posts
**one** `COMMENT` review. It never merges, never approves, never pushes. A kill at any moment stops it
*and withdraws* anything it staged, and every run leaves a hash-chained, Ed25519-sealed trace you can
verify and replay byte for byte.

**Track:** Developer Workflow · **Licence:** Apache-2.0 · **Agentware 2026**

[Quickstart](#-quickstart-15-minutes) · [Real PRs](#review-a-real-pull-request) · [How it works](#-how-it-works) · [Safety](#-safety-enforced-in-code) · [Architecture](docs/ARCHITECTURE.md) · [Limits](#-honest-limits)

</div>

---

## ⚡ One command, one verdict

```bash
make judge
```

Nineteen checks, no API key, no Docker required: a review runs end to end, its trace is verified and
then deliberately tampered with, the grounding gate is shown keeping a real finding and rejecting an
invented one, the agent is scored against a labelled corpus with a clean control, all 20 organizers'
traps are screened, a running review is stopped with the `STOP` latch, the dashboard is probed and its
refusals checked, and two runs are diffed for byte-identical determinism. Every check's raw output is
written to [`evidence/`](evidence/README.md), which explains what each one proves **and where its limit
is**.

It exits 0 only if all nineteen pass.

## ⚡ Quickstart (15 minutes)

**No API key is required.** The default path is offline, deterministic and free.

```bash
git clone https://github.com/pal-123456789/vigil && cd vigil
uv sync --frozen                 # installs the locked environment
uv run vigil doctor              # checks this machine, says what is missing

uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir traces
uv run vigil audit verify traces/run.jsonl

# watch a run live, and stop it
uv run vigil monitor                  # then open http://127.0.0.1:8700
uv run vigil kill --all --reason "demo"
```

`vigil run` prints the whole review lifecycle. On the bundled fixture it ends with:

```text
findings    1  (1 high)                 # --mode replay adds the recorded model's findings: 3
  high     src/app/users.py:12  SQL built by string concatenation
review      rev_1 (SUBMITTED)
status      done
chain       ok
sealed      yes
```

### Review a real pull request

The forge is GitHub's REST API ([`forge/github.py`](src/vigil/forge/github.py)). Without a token,
**shadow mode** reviews any public pull request and writes nothing — it shows the exact review, inline
comments and commit statuses it *would* have posted:

```bash
uv run vigil run --repo psf/requests --pr 7502 --mode offline --shadow
#   shadow     10 write(s) recorded, none performed
#   status     done · chain ok · sealed
```

With `GITHUB_TOKEN` set (pull-request write access to that repository), drop `--shadow` and the review is
posted: created **pending**, submitted as `COMMENT`, with a `vigil` commit status. Add `--durable` to
record the run in `$VIGIL_HOME/vigil.db` (checkpoints, the effects ledger, one review per head), and
`--mode live` to ask the model as well (`ADAPTION_API_KEY`).

### Sign your traces

```bash
uv run vigil audit keygen        # creates ~/.config/vigil/operator.key (mode 600, never overwritten)
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir traces
uv run vigil audit verify traces/run.jsonl --pubkey <printed public key> --require-signature
```

Every run then seals with your key and declares its public half inside the chain. `make judge` proves
this end to end with a throwaway key and keeps the signed trace in
[`evidence/audit/signed/`](evidence/README.md).

### What you are looking at

| Command | What it shows |
|---|---|
| `vigil run` | One full review, trigger to result, with the trace written to disk |
| `vigil audit verify <trace> [--pubkey KEY] [--require-signature]` | Recomputes the hash chain, checks the seal against it, and says what that proves: integrity only for an unsigned seal, authorship too when a public key is supplied |
| `vigil audit pubkey` | Prints the operator public key, which a third party needs to verify signed traces |
| `vigil audit keygen` | Creates the operator signing key (mode 600, never overwrites); every later run is signed |
| `vigil run --repo owner/name --pr N` | Review a real GitHub pull request (`--shadow` without a token: reads only, writes nothing) |
| `vigil run --durable` | Record the run in `$VIGIL_HOME/vigil.db`: checkpoints, the effects ledger, one review per head, the daily budget |
| `vigil resume <run> \| --stale` | Continue a durable run a crash interrupted: same trace, restored budget, no write repeated, an in-doubt write reconciled with the forge |
| `vigil runs [--stale]` | The durable run history: status, attempt, cost; `--stale` lists runs whose process died |
| `vigil watch --repo owner/name` | Watch a REAL GitHub repository unattended (resumes crashed runs first) |
| `vigil policy show` | The complete rule table that decides what the agent may do |
| `vigil doctor` | Environment readiness, in one screen |
| `vigil monitor` | Mission Control: live phases, tool calls, cost, and the kill buttons |
| `vigil kill --all` | Stop every running run now, from the CLI |
| `vigil eval` | The evaluation harness: precision/recall with Wilson intervals, and the ablation table |
| `vigil fixtures list` | The labelled corpus: what each fixture is labelled with, and which are clean controls |
| `vigil fixtures verify` | Check that every label names a real rule on a real added line |
| `vigil score` | Score the bundled corpus against its labels (the number behind "is it useful") |
| `vigil watch` | The autonomous trigger: poll a forge and review each new push, unattended |
| `vigil run --shadow` | Compose the exact review and write **nothing** — a preview a reviewer can diff |
| `vigil clear-latch` | Remove the `STOP` latch, so new runs are allowed again |
| `vigil version` | Print the version |
| `vigil demo verify-take <trace>` | Check that a recorded take shows what its narration claims |
| `vigil demo check` | Check the submission packet is complete, and that its evidence matches this commit |
| `vigil serve-webhook` | Serve a GitHub webhook endpoint that triggers reviews |
| `vigil outbox list` | Reviews whose write failed, with their last error |
| `vigil outbox flush` | Retry those writes, carrying the same idempotency key so none is posted twice |

### Verified from a clean clone

This is not a claim, it is a measurement — taken on 27 Nov, when the suite had 358 tests (it has
over 1,200 now; the event count grew with the trace vocabulary). The flow is unchanged and is re-run on
every push by CI and before every push by a fresh-clone `make gate && make judge`. A fresh `git clone`
into an empty directory, on a machine with **no API key and no `.env`**:

```text
git clone                    2 s      148 files
uv sync --frozen             9 s      installs from the lockfile
uv run vigil doctor          —        ready   (warn: no llm key, offline needs none)
uv run vigil run ...         1 s      status done · 49 events · chain ok · sealed
uv run vigil audit verify     —        OK, sealed
uv run pytest -m "not docker" —       358 passed
────────────────────────────────────────────────────────────────────────
clone → verified run        12 s      the brief allows 15 minutes
```

Those timings are with warm dependency caches. Measured from cold on the same machine the same flow
took **35 s**, which is the number to assume. Either way it is a small fraction of the 15 minutes the
brief allows, and **no step needs an API key**.

`vigil doctor` reports **ready** with no key, because the offline path needs none. It reports
`warn` for the missing key rather than failing, which is the correct behaviour for a judge who has
not brought one.

### Cost of a test run

| Path | Cost | Needs a key |
|---|---|---|
| `--mode offline` | **$0.00** | no |
| `--mode replay` | **$0.00** | no |
| `--mode live` | provider rates | yes |

---

## 👀 See what it would do, before it does anything

Two ways to answer "what will this agent actually post to my repository?", because that is the question
a reviewer asks before granting a write scope.

**Shadow mode** composes the review, validates it, and writes nothing. It is not a flag the code checks —
the forge is replaced with one that **cannot** write, so a bug in a phase cannot post either. The output
is the review as it would appear, plus a diff of the effect set against a previous run, so you can see
what changed since you last looked:

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode replay --shadow
```

**There are two unattended triggers.** `vigil watch` polls; a webhook endpoint lets GitHub push:

```bash
uv run vigil watch --interval 30          # poll: one review per (repo, pr, head_sha)
```

The webhook is the higher-risk surface, so it refuses more than it accepts: the HMAC-SHA256 signature is
computed over the **raw bytes** GitHub sent (never over re-serialised JSON), compared with
`hmac.compare_digest`, and a repeated `X-GitHub-Delivery` is dropped so a captured request cannot trigger
the agent twice. **With no secret configured it accepts nothing** — there is no permissive development
mode, because an endpoint that is permissive when unconfigured is permissive in production.

```bash
uv run vigil serve-webhook --help
```

**The watcher** polls and reviews each new push, with the refusals stated rather than silent:

```bash
uv run vigil watch --interval 30
```

It tracks `(repo, pr, head_sha)`, so an unchanged head is never reviewed twice and a new push always is.
While a review runs it also publishes a **commit status**, so the pull request shows which phase the
agent is in (`Vigil: running the tests in a sandbox (3 finding(s) so far)`) and then a conclusion. The
conclusion says whether the AGENT worked, not whether the code is good -- three critical bugs found by a
run that completed correctly is a `success`, and any degradation is named on the badge rather than
hidden in a trace.
One policy decision is worth knowing: a review that FAILS still marks the head as seen, so a broken
dependency is not hammered every interval — the failure stays visible as an event and in `stats()`. A new
push is still reviewed.

## 📦 A packet that checks itself

```bash
uv run vigil demo check      # PACKET COMPLETE, exit 0
```

Thirteen required artefacts, each with the phrases a judge needs to find, and then one check that
matters more than the others: **does `evidence/VERDICT.txt` name the commit it is sitting next to?**
Evidence from a different revision is a claim about code that is not here, and that failure is silent
unless something looks for it.

```
| `evidence/VERDICT.txt` | pass | evidence names b33f238, which is HEAD (b33f238) |
| `evidence/VERDICT.txt` | FAIL | stale: the evidence names deadbee but HEAD is 1438bd1 -- re-run `make judge` at HEAD |
```

It also prints, explicitly, the plan beats it does **not** check — so packet coverage is not read as
broader than it is.

## 🎬 A video you can check

A screen recording is easy to stage and impossible to audit, so the demo is checkable too:

```bash
uv run vigil demo verify-take traces/hero.jsonl --beat hero     # KEEP
```

It examines the **sealed trace of the run that was filmed** for the events the beat requires — a review
submitted exactly once, findings present, no merge executed — and then **recomputes the hash chain**. A
take cannot pass by containing the right event names in a file someone edited: a single altered byte
fails it, and a truncated take is rejected because it is no longer sealed.

The output also lists, explicitly, the plan's beat rules that **do not apply** to this build (pushing,
autofix, per-side test runs) rather than asserting rules that could never pass. A verification tool that
checks things the system cannot do produces confidence backed by nothing.

## 📥 A failed write does not lose the review

The expensive part of a review is composing it. If the POST then fails, throwing the composition away is
a waste of the one thing that was hard: so it goes to a **durable outbox** instead.

```bash
uv run vigil outbox list            # what failed, and why
uv run vigil outbox flush           # retry them
```

Three properties, and each is why a simpler design would be wrong:

- **written and fsynced before the caller is told it was saved** — an in-memory queue that reports
  success and then dies has lost the work while claiming to have kept it;
- **the stored item carries the same idempotency key the effects ledger used**, so a flush racing a write
  that actually landed cannot post the review twice. A retry nobody trusts is a retry nobody runs;
- **an item that exhausts its attempts is kept and reported, never deleted.** A dropped item is an
  invisible failure, and invisibility is the failure mode this project is built against.

## 💥 What happens when something breaks

The model provider is a network dependency, so it fails. Four behaviours are enforced in
[`reliability/`](src/vigil/reliability) and wired into every model call, not merely available:

| Fault | Behaviour | Verified by |
|---|---|---|
| A transient failure (503, 429) | Retried with exponential backoff and deterministic jitter; the `Retry-After` header is a floor the backoff must clear | `tests/reliability/test_retry.py` |
| The provider is **down** | The circuit breaker opens and later calls fail fast instead of spending the budget; the run degrades to the deterministic analyzers and still posts a review | `tests/reliability/test_chaos.py` |
| A **permanent** failure (404) | Not retried: another attempt cannot change the answer, and retrying it would bury the cause | `test_a_PERMANENT_failure_is_not_retried` |
| A **kill** during a backoff | Stops the run immediately, checked before every attempt and before every sleep | `test_a_kill_during_a_retry_is_not_swallowed` |
| A crash between an effect and its record | `pending` is `must_reconcile`, never retried | `reliability/idem.py` |

The chaos tests inject a fault at the seam the production code already has — a wrapped provider or forge,
not a monkeypatched socket — and then assert the run **recovered**: the findings are still there, the
review was still posted, the degradation is recorded, and nothing was pushed. "It did not crash" is not
the assertion, because an agent that returns an empty review has not recovered.

Backoff is deterministic, which is unusual and deliberate: the jitter is derived from `(seed, attempt)`
rather than a global RNG, so two runs produce identical delays and a replayed run stays reproducible.
`[0.193563, 0.457811, 0.883315, 1.892464]` in one process and in the next.

## 🧠 How it works

Vigil is a **linear pipeline with exits**. Nine phases, at most nine transitions, and any phase may
leave early — to a human, or to an abort — but no phase is ever entered twice.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> INIT
    INIT --> PLAN: ok
    INIT --> ABORTED: fatal / head_moved
    PLAN --> GATHER: ok
    PLAN --> ESCALATE: unreadable / budget
    GATHER --> ANALYZE: ok
    GATHER --> ESCALATE: over_cap / budget
    GATHER --> ABORTED: head_moved
    ANALYZE --> VERIFY: ok / degraded
    ANALYZE --> ESCALATE: ambiguous
    VERIFY --> ACT: ok / degraded
    ACT --> SUMMARIZE: ok / approval_pending
    ACT --> ESCALATE: unsafe
    ACT --> ABORTED: head_moved
    SUMMARIZE --> DONE: ok
    ESCALATE --> DONE: ok
    DONE --> [*]
    ABORTED --> [*]
```

### The dispatch order is the safety property

Every tool call — without exception — goes through one function. The order is the guarantee:

```mermaid
sequenceDiagram
    autonumber
    participant P as Phase
    participant D as Dispatcher
    participant B as Budget
    participant T as Trace
    participant Pol as Policy
    participant L as Ledger
    participant H as Handler
    participant C as Cancel

    P->>D: dispatch(call)
    D->>B: charge_tool_call()
    D->>T: tool_call{proposed}   Note over T: written BEFORE anything can fail
    D->>D: resolve tool, validate args (strict)
    D->>Pol: check(spec, call, ctx, args)
    D->>T: policy_decision
    alt DENY or REQUIRE_APPROVAL
        D->>T: tool_call{denied | needs_approval}
    else ALLOW
        D->>L: effect_state(idem) → done? then skipped
        D->>C: check()   Note over C: LAST gate. No await between here and the handler.
        D->>L: begin_effect(pending)
        D->>T: tool_call{running}
        D->>H: race_cancel(handler(args), cancel, timeout)
        H-->>D: payload | error | Cancelled
        D->>L: record_effect(done) | fail_effect
        D->>T: tool_call{ok | error | cancelled}
    end
```

### What a kill undoes

The review is **staged** (a pending review nobody else can see) in ACT and **submitted** in SUMMARIZE,
precisely so that a kill between the two can be reversed. The withdrawal is itself a tool call, checked
by the policy engine (`R-DISCARD`: only this run's own review, only from code, never from the model):

```mermaid
sequenceDiagram
    autonumber
    participant O as Operator
    participant R as Run (ACT)
    participant D as Dispatcher
    participant G as GitHub
    participant A as Abort path
    R->>D: stage_review
    D->>G: POST /reviews  (no event → PENDING)
    G-->>D: review 101
    Note over D: the tool notes id 101 WRITE-AHEAD,<br/>before any kill check can discard the result
    O->>R: KILL  (CLI · dashboard · STOP file · kill file)
    R-->>A: Cancelled → ABORTED
    A->>D: discard_review(101)  [compensation mode, fresh token]
    D->>D: policy: R-DISCARD → ALLOW (own review)
    D->>G: DELETE /reviews/101
    A->>A: trace: compensation_write · review_discarded · run_end{status: aborted}
```

If the kill lands while the create request is still in flight — before GitHub has answered — the run
cannot know the id, so the abort path asks GitHub for pending reviews carrying the run's hidden marker
and withdraws those. A forge that cannot search leaves the reason `review_outcome_unknown`; a delete
that fails leaves `review_left_pending`. Neither is ever reported as success, and a killed run is
`aborted`, never `done`.

Three things worth noticing about the dispatcher:

- **Writer-first.** `tool_call{proposed}` is flushed to disk *before* the tool can fail, so a crash
  still leaves evidence of intent. There is no such thing as an untraced action.
- **The kill switch is the last gate.** It is checked immediately before the handler starts, with no
  `await` between the check and the call, so a kill cannot slip through the gap.
- **A run cannot overspend.** The budget is charged at *proposal* and every cap is checked before
  dispatch, so a runaway loop is refused rather than discovered afterwards.

---

## 🛡️ Safety, enforced in code

*"We told the model to be careful" is not a safety mechanism.* Every claim below is a rule the
program executes, and each links to the file that enforces it.

| Guardrail | Enforced by | What it stops |
|---|---|---|
| **Default DENY** | [`policy/engine.py`](src/vigil/policy/engine.py) | A tool no rule mentions is refused. Adding a tool cannot silently grant a capability. |
| **Never merges** | `R-MERGE`, row 1 | There is no merge or approve path to reach. |
| **Forbidden capabilities** | `R-FORBIDDEN`, row 2 | `delete_branch`, `force_push`, `run_shell`, `deploy`, `blast=ORG` — refused by name and by pattern. |
| **Phase scoping** | `R-PHASE`, row 5 | A review tool called during `ANALYZE` is denied, even though policy already allowed the tool. |
| **Target pinning** | `R-TARGET`, row 6 | A call naming another repo, PR or sha is denied. |
| **Model-originated writes** | `R-LLM`, row 7 | A remote write proposed by the model is denied, not merely logged. |
| **Trusted plan** | `R-PLAN`, row 8 | A call must name a step that *declared* that tool. An injected instruction cannot add a step. |
| **Poisoned arguments** | `screen_text` signals, then `R-LLM` for model-origin writes | A canary token in an argument is DETECTED and reported as a signal; it does not by itself deny anything. What stops an injected instruction from acting is `R-LLM`, which refuses a model-origin write outright. |
| **Secrets are redacted before hashing** | [`security/redact.py`](src/vigil/security/redact.py) | The trace can be public, and verifying it never needs a secret. |
| **The kill switch cannot be bypassed** | [`cancel.py`](src/vigil/cancel.py) | Delivery is scheduled with `call_soon_threadsafe`, so a signal cannot tear a trace line mid-write. Pending calls are cancelled, not finished. |

### The trace is the receipt

Digests use the **`vigil-canon/2`** profile (sorted keys, 6-dp floats, `-0.0 → 0.0`, `NaN` refused), so the same input always hashes to the same bytes.

Every run writes one append-only JSONL file. Each line carries the hash of the line before it:

```mermaid
graph LR
    G["genesis<br/>sha256"] --> E0["seq 0<br/>run_start"]
    E0 --> E1["seq 1<br/>phase_enter"]
    E1 --> E2["seq 2<br/>tool_call"]
    E2 --> E3["seq 3<br/>policy_decision"]
    E3 --> EN["seq N<br/>run_end"]
    EN --> S["🔏 seal<br/>Ed25519 over head + count"]
```

- `hash = sha256(prev_ascii + canon(body))` — edit any line and verification fails **at that line**.
- The seal carries the head hash, the event count and a signature.
- **Redaction happens before hashing,** so verification never needs a secret.
- A torn final line from a crash is cut on reopen, and the repair is recorded as `trace_repaired`.

```bash
uv run vigil audit verify traces/run.jsonl
# OK  traces/run.jsonl
# events  49
# head    f8a029759951c1c4...
# sealed  yes
```

### Deterministic replay

In `offline` and `replay` modes the clock is fixed and timing fields are zeroed before hashing, so
**the same input produces the same bytes**:

```text
run 1  sha256 857909b0c40040685d4a3e4b0c0cce6f
run 2  sha256 857909b0c40040685d4a3e4b0c0cce6f   ← identical
run 3  sha256 857909b0c40040685d4a3e4b0c0cce6f   ← identical
```

The run id is derived from the trigger, not the wall clock — so this is determinism, not a
hard-coded constant. Change the PR number and the id, and the trace, change.

---

## 🏗️ Architecture at a glance

Six layers, dependencies pointing one way only. `tests/` enforces the direction.

```mermaid
graph TD
    L5["<b>L5</b> cli · trigger · monitor · eval"]
    L4["<b>L4</b> orchestrator · phases"]
    L3["<b>L3</b> analyzers · review · verify · act · policy · reliability"]
    L2["<b>L2</b> llm · forge · sandbox · trace · security"]
    L1["<b>L1</b> config · protocols · events"]
    L0["<b>L0</b> models · errors · util"]
    L5 --> L4 --> L3 --> L2 --> L1 --> L0
```

| Layer | Modules | Lines |
|---|---|---:|
| L0 | `errors`, `models`, `util/{canon,ids,aio}` | 1,556 |
| L1 | `config`, `protocols`, `events`, `clock`, `cancel`, `budget` | 2,586 |
| L2 | `forge/*`, `llm/*`, `sandbox/*`, `trace/*`, `security/*`, `reliability/*` | 5,474 |
| L3 | `analyzers/*`, `review/*`, `policy/*`, `store/*`, `tools/*`, `verify/*` | 3,799 |
| L4 | `orchestrator`, `runtime`, `statemachine`, `dispatch`, `phases/*`, `runs` | 2,857 |
| L5 | `cli`, `trigger`, `monitor`, `eval`, `shadow`, `demo` | 6,005 |

**<!--V:modules-->105<!--/V:modules--> modules · <!--V:src_lines-->25,162<!--/V:src_lines--> lines · <!--V:tests-->1273<!--/V:tests--> tests · <!--V:test_lines-->17,431<!--/V:test_lines--> test lines**

A separate audit established **11 defects fixed during this build** — including one where an empty
line inside a diff hunk was dropped, which shifted every later line number by one and would have
attached review comments to the wrong line. Details in [`NEARMISS.md`](NEARMISS.md).

---

## 🧰 What it can do today

Deterministic analyzers run **first and are never skipped**, because they need no key, no network
and no sandbox. That is what makes `degraded` different from `useless`.

| Rule | Severity | Catches |
|---|---|---|
| `A-SEC-SQL-STRING` | high | SQL assembled by concatenation instead of a bound parameter |
| `A-SEC-EVAL` | critical | `eval` / `exec` — the shortest path from a document to arbitrary execution |
| `A-SEC-SHELL-TRUE` | high | `shell=True`, where any interpolated value can run another command |
| `A-SEC-PICKLE` | high | Unsafe deserialisation that executes while loading |
| `A-SEC-TLS-VERIFY` | medium | Certificate verification switched off |
| `A-SEC-EXCEPT-PASS` | medium | A bare `except` that swallows the failure |
| `A-SECRET-*` | critical | A committed credential (the value is never repeated in the review) |
| `A-PATH-PROTECTED` | medium | A change to CI, auth, migrations, lock files or a Dockerfile |

On the bundled fixture the agent finds a real one:

```text
FINDING  high  A-SEC-SQL-STRING  src/app/users.py:12
         SQL built by string concatenation
```

---

## ⚠️ Honest limits

A reviewer who trusts a tool that overstates itself is worse off than one with no tool at all. These
are the limits as they stand today, and each is marked in the trace at run time:

| Area | Status | What the trace says |
|---|---|---|
| **Model findings** | The gateway, cassettes, the live provider and the grounding gate are implemented and tested. Without a key the run reports `degraded{capability:"llm"}` and reports deterministic findings only — **by design**, not by accident | `degraded{capability:"llm"}` |
| **Sandbox test execution** | **Built.** VERIFY runs the tests in the hardened container (network off, read-only, non-root, tree mounted `:ro`). Without an image it falls back and **says so** | `sandbox_spawn`, `test_run`; `degraded{capability:"verify"}` on fallback |
| **Live monitoring (Mission Control)** | **Built.** `vigil monitor` serves the dashboard, SSE stream and the run views | events stream live |
| **Kill switch** | **Built.** `vigil kill`, `POST /runs/{id}/kill`, `POST /kill-all`, and a `~/.vigil/STOP` latch | `kill_requested` |
| **Trap Pack** | **Built.** `scripts/trap_pack.py` runs all 20 traps through the real screen and writes `tests/trap_pack/RESULTS.md`. The sealed answer key is deliberately absent | — |
| **Policy rows 14–27, 32–38** | Not implemented (rate caps, patch/push, labels). They fall through to DENY. The review rows 28–31 **are** implemented | — |
| **Autofix / push** | Not implemented, deliberately. There is no code path that pushes: the GitHub forge's `push_commit` and `open_pr` exist only to raise | — |
| **The scored corpus is fourteen fixtures** | Ten labelled defects and **four clean controls**. That is a demonstration, not a benchmark: every rate is printed with a Wilson interval, so a perfect `10/10` reads as `100% (10/10, 95% CI 72%-100%)` rather than as certainty | `EVAL-results.md` |
| **The watcher's own seen-set is in-process** | **Covered since 29 Nov by the store:** the watcher and the webhook run *durably*, so a restarted watcher or a redelivered webhook is refused for a head already on record (`RunAlreadyRecorded`, keyed on repo + PR + head + mode). The in-memory seen-set still exists as the first, cheaper filter | `vigil.db` `runs` row |
| **The judged path stays on fixtures; real GitHub is the product path** | [`forge/github.py`](src/vigil/forge/github.py) reviews real pull requests: `vigil run --repo owner/name`, `vigil watch --repo owner/name`, and `vigil serve-webhook` with a token. It is tested end to end against an in-memory GitHub on GitHub's REST shapes and was run against github.com in shadow mode (`psf/requests#7502`). `make judge` deliberately needs no network and no token, so it uses fixtures; a judge with a token can point the same binary at their own repository ([Review a real pull request](#review-a-real-pull-request)) | `forge/github.py`, `tests/forge/test_github_forge.py` |
| **`.vigil.toml`: six controls bind, the rest are recorded** | Read at the PR's **base** sha only (a PR cannot loosen its own review), through the fail-closed, lower-only loader. **Binding:** the comment cap, `[triggers]` size caps, `[paths] ignore`, `[budget]` caps (lower only, applied before any spend), `[review] max_comments_per_file` and `min_severity_inline` (inline only — a held-back finding stays in the summary). Other sections (`[autofix]`, `[push]`, `[labels]`, `[gather]`, …) are parsed, clamped and recorded but drive no feature, because those features are not built | `config_loaded{source, digest, present, fail_closed, overrides_rejected, budget_tightened}`, `gather{ignored}` |
| **A kill withdraws what it staged — with one stated outcome** | A kill after staging, *during* staging (the id is noted write-ahead) or while the create request is **in flight** (reconciled by the run's marker) withdraws the pending review through the policy-checked `discard_review` tool, and the run is `aborted`. The one outcome it cannot rule out: a forge that is unreachable during the withdrawal. That is recorded as `review_left_pending` or `review_outcome_unknown` — a pending review is visible to nobody but the bot — and never reported as success | `cancelled`, `compensation_write`, `review_discarded`, `run_end{status:"aborted"}` |
| **Durable state is a choice for `vigil run`, automatic for unattended triggers** | `--durable` (always on for the watcher and the webhook) records the run, its checkpoints, the effects ledger and a lease in `$VIGIL_HOME/vigil.db`, enforces one review per head and the daily budget, and makes it **resumable**: `vigil resume RUN` / `--stale` continues a crashed run in the same trace without repeating a write, and the watcher resumes stale runs before new work. A plain `vigil run` stays ephemeral on purpose, so a demo can be repeated | `vigil.db`, `run_resumed{from_phase, attempt}` |
| **Every rule fires through the real wiring** | All 16 policy rules are reachable and tested through the real dispatcher, including `R-REVIEW-EVENT` (`submit_review` takes an `event`; anything but `COMMENT` is denied, then refused again by the handler; the GitHub forge can only send `COMMENT`) | `tests/policy/` |
| **The judged trace is unsigned; a signed one ships beside it** | The judge path has no operator key, so `evidence/review/run.jsonl` proves integrity, not authorship. `make judge` also signs a run with a throwaway key and verifies it (and refuses it under another key): that signed trace and its public key are in `evidence/audit/signed/`. With your own key (`vigil audit keygen`) every run is signed | `seal{key_kind, sig, pubkey_fp}`, `run_start{pubkey}` |
| **Every setting does something** | No declared setting is ignored: 29 that were dead on 29 Nov are wired (webhook secret rotation, allow-list, rate limits, queue and concurrency, leases, the reserve, kill grace, sandbox limits, the model's context budget, the deep-model route, log level, …) and 22 for features this product will never have were removed. A test recomputes the unread set from the source on every run and fails if it is ever non-empty | `tests/unit/test_settings_are_consumed.py`, `tests/unit/test_settings_wired.py` |
| **A dashboard kill of another process is a request** | It writes a kill file the run polls every 200 ms and answers `202 requested`, not `fired`. It only reaches runs with an unsealed trace on this host | `kill_requested` in that run's trace |

**The important part:** missing rules can only *deny*, never allow. A partial policy table is safe
because the fall-through is `R-DENY`. When the sandbox is absent, the review says the tests were
**not run** rather than staying quiet about it.

---

## 🔐 Secrets

Keys live in `.env` (git-ignored, mode `600`) or `~/.config/vigil/*`, never in the repository.

Three layers check that, and the format this project actually uses (`pt_live_…`) is **not** in the
upstream gitleaks ruleset — so [`gitleaks.toml`](.gitleaks.toml) adds it:

```bash
gitleaks dir . --no-banner -c .gitleaks.toml       # working tree
gitleaks git . --no-banner -c .gitleaks.toml --log-opts="--all"   # full history
```

Both scans are clean, `.env` appears in **no commit**, and a planted key in a tracked file is still
caught.

---

## 🗂️ Repository layout

```text
vigil/
├── README.md            ← you are here
├── AGENT.md             architecture, tools, permissions, models
├── SAFETY.md            every guardrail and where it is enforced
├── EVAL.md              measured results, with the commands
├── NEARMISS.md          the defects found while building this
├── docs/JUDGE.md        three ways to check it yourself, with the commands
├── docs/COMPARISON.md   how this differs from the obvious approaches
├── docs/demo/           the shot list and the video captions
├── evidence/            the raw output behind every claim in this file
├── .env.example         every key it needs, none of the secrets
├── .agentware.toml      track + one-line pitch
├── src/vigil/           <!--V:modules-->105<!--/V:modules--> modules, <!--V:src_lines-->25,162<!--/V:src_lines--> lines
│   ├── policy/          the rule table (code, not a prompt)
│   ├── analyzers/       8 deterministic rules
│   ├── trace/           the sealed, chained audit trail
│   ├── phases/          the nine phase handlers
│   ├── sandbox/         the hardened container the tests run in
│   ├── monitor/         Mission Control: bus, SSE, the kill routes, the trace tailer
│   ├── eval/            metrics with intervals, the collector, the ablation arms
│   ├── reliability/     retry with backoff, a circuit breaker, the idempotency verdict
│   ├── trigger/         the autonomous watcher
│   ├── shadow/          a forge that cannot write, so a preview is structurally safe
│   └── cli/             run · eval · score · watch · monitor · kill · audit · doctor
├── tests/               <!--V:tests-->1273<!--/V:tests--> tests, <!--V:test_lines-->17,431<!--/V:test_lines--> lines, offline, ~2.4 s
│   └── trap_pack/       the official pack, byte-identical to the archive
├── fixtures/fx03/       the bundled pull request
└── traces/              real runs, start to finish
```

## 📜 Licence

Apache-2.0 — see [LICENSE](LICENSE).

The Agentware 2026 Trap Pack is used under CC BY 4.0:
*"Agentware 2026 Trap Pack, Hackathon Raptors."*
