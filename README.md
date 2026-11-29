<div align="center">

<img src="docs/img/hero.svg" alt="Vigil: an autonomous pull-request reviewer that reviews, proves, and never merges. Nine phases from INIT to DONE, with policy as code, findings proven on the diff, a kill switch that withdraws, and a hash-chained sealed trace." width="100%">

[![CI](https://github.com/pal-123456789/vigil/actions/workflows/ci.yml/badge.svg)](https://github.com/pal-123456789/vigil/actions/workflows/ci.yml)
[![Site](https://github.com/pal-123456789/vigil/actions/workflows/pages.yml/badge.svg)](https://pal-123456789.github.io/vigil/)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab)
![No API key needed](https://img.shields.io/badge/API%20key-not%20required-2dd4bf)
![Policy: default DENY](https://img.shields.io/badge/policy-default%20DENY-fb7185)
![Licence: Apache-2.0](https://img.shields.io/badge/licence-Apache--2.0-818cf8)

**Track:** Developer Workflow · **Agentware 2026** · **[▶ Watch the 3-minute demo](https://youtu.be/3lBGtPPBf9g)**

**▶ Browse it as a site, no clone needed: <https://pal-123456789.github.io/vigil/>**<br>
The sealed trace, the labelled corpus, the ablation table and the tamper bench. The site recomputes the
trace's hash chain **in your browser**, and a Tamper button breaks one byte so you can watch the chain fail.

[Quickstart](#-quickstart-15-minutes) · [Real PRs](#review-a-real-pull-request) · [How it works](#-how-it-works) · [Safety](#safety) · [Rubric](docs/RUBRIC.md) · [Operations](docs/OPERATIONS.md) · [Architecture](docs/ARCHITECTURE.md) · [Limits](#honest-limits)

</div>

---

## In thirty seconds

Vigil reads a pull request, either a bundled fixture or **a real one on GitHub**. It screens the PR for
prompt injection, finds defects with deterministic analyzers, and asks a model only for findings it can
then **prove against the diff**. It runs the tests in a hardened sandbox when one is present, and posts
**one** `COMMENT` review.

|  | What it does | What makes it true |
|---|---|---|
| 🤖 | **Works unattended** on real repositories, one review per push | a watcher and a signed webhook; a durable store that resumes after a crash |
| 🔎 | **Publishes only what it can prove** | the grounding gate: file in the diff, line on the side claimed, quote in that line |
| 🛡️ | **Cannot merge, approve or push** | <!--V:policy_rules-->16<!--/V:policy_rules--> policy rules in code, first match wins, **default DENY** |
| 🛑 | **Stops on command, and takes back what it staged** | four kill channels; the staged review is withdrawn through a policy-checked tool |
| 🧾 | **Leaves a receipt anyone can check** | a hash-chained, Ed25519-sealed trace that replays byte for byte |

## Where to start

| If you are… | Read | Time |
|---|---|---|
| **Judging** the project | [`docs/RUBRIC.md`](docs/RUBRIC.md) (every criterion, with its proof) → [`docs/JUDGE.md`](docs/JUDGE.md) | 5 min |
| **Running** it | [Quickstart](#-quickstart-15-minutes) → [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | 15 min |
| **Reviewing the design** | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) → [`AGENT.md`](AGENT.md) → [`SAFETY.md`](SAFETY.md) | 20 min |
| **Checking the numbers** | [`EVAL.md`](EVAL.md) → [`evidence/`](evidence/README.md) | 10 min |
| Curious what went wrong on the way | [`NEARMISS.md`](NEARMISS.md) | — |

Every document is indexed in [`docs/README.md`](docs/README.md).

---

## ⚡ One command, one verdict

```bash
make judge
```

Nineteen checks, no API key, no Docker. In order, it:
- runs a review end to end;
- verifies its trace, then deliberately tampers with it;
- shows the grounding gate keeping a real finding and rejecting an invented one;
- scores the agent against a labelled corpus with clean controls;
- screens all 20 of the organizers' traps;
- stops a running review with the `STOP` latch;
- probes the dashboard and checks its refusals;
- diffs two runs for byte-identical determinism.

Every check's raw output goes to [`evidence/`](evidence/README.md), which explains what each one proves
**and where its limit is**. The command exits 0 only if all nineteen pass.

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
  high     src/app/users.py:12  SQL built by string concatenation
review      rev_1 (SUBMITTED)
degraded    llm, verify
  the tests were NOT run in a sandbox; the review says so
  no model was consulted; deterministic analyzers only
status      done
events      57
chain       ok
sealed      yes
```

`--mode replay` adds the recorded model's findings. Run it again into the same `--trace-dir` and the
previous trace is kept as `run.1.jsonl`. A trace is evidence, and Vigil never overwrites one.

### Review a real pull request

The forge is GitHub's REST API ([`forge/github.py`](src/vigil/forge/github.py)). Without a token,
**shadow mode** reviews any public pull request and writes nothing. It shows the exact review, inline
comments and commit statuses it *would* have posted:

```bash
uv run vigil run --repo psf/requests --pr 7502 --mode offline --shadow
#   shadow     10 write(s) recorded, none performed
#   status     done · chain ok · sealed
```

With `GITHUB_TOKEN` set (pull-request write access to that repository), drop `--shadow` and the review is
posted: created **pending**, submitted as `COMMENT`, with a `vigil` commit status. Add `--durable` to
record the run in `$VIGIL_HOME/vigil.db` (checkpoints, the effects ledger, one review per head). Add
`--mode live` to ask the model as well (`ADAPTION_API_KEY`). Unattended operation, the webhook and every
setting are in [`docs/OPERATIONS.md`](docs/OPERATIONS.md).

### Sign your traces

```bash
uv run vigil audit keygen        # creates ~/.config/vigil/operator.key (mode 600, never overwritten)
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir traces
uv run vigil audit verify traces/run.jsonl --pubkey <printed public key> --require-signature
```

Every run then seals with your key and declares its public half inside the chain. `make judge` proves
this end to end with a throwaway key and keeps the signed trace in
[`evidence/audit/signed/`](evidence/README.md).

### Every command

| Command | What it shows |
|---|---|
| `vigil run` | One full review, trigger to result, with the trace written to disk |
| `vigil run --repo owner/name --pr N` | Review a real GitHub pull request (`--shadow` without a token: reads only, writes nothing) |
| `vigil run --shadow` | Compose the exact review and write **nothing**: a preview a reviewer can diff |
| `vigil run --durable` | Record the run in `$VIGIL_HOME/vigil.db`: checkpoints, the effects ledger, one review per head, the daily budget |
| `vigil watch` | The autonomous trigger: poll a forge and review each new push, unattended |
| `vigil watch --repo owner/name` | Watch a REAL GitHub repository unattended (resumes crashed runs first) |
| `vigil serve-webhook` | Serve a GitHub webhook endpoint that triggers reviews |
| `vigil resume <run> \| --stale` | Continue a durable run a crash interrupted: same trace, restored budget, no write repeated, an in-doubt write reconciled with the forge |
| `vigil runs [--stale]` | The durable run history: status, attempt, cost; `--stale` lists runs whose process died |
| `vigil monitor` | Mission Control: live phases, tool calls, cost, and the kill buttons |
| `vigil kill --all` | Stop every running run now, from the CLI (`--latch` also blocks new ones) |
| `vigil clear-latch` | Remove the `STOP` latch, so new runs are allowed again |
| `vigil audit verify <trace> [--pubkey KEY] [--require-signature]` | Recomputes the hash chain, checks the seal against it, and says what that proves: integrity only for an unsigned seal, authorship too when a public key is supplied |
| `vigil audit keygen` | Creates the operator signing key (mode 600, never overwrites); every later run is signed |
| `vigil audit pubkey` | Prints the operator public key, which a third party needs to verify signed traces |
| `vigil policy show` | The complete rule table that decides what the agent may do |
| `vigil eval` | The evaluation harness: precision/recall with Wilson intervals, and the ablation table |
| `vigil score` | Score the bundled corpus against its labels (the number behind "is it useful") |
| `vigil fixtures list` | The labelled corpus: what each fixture is labelled with, and which are clean controls |
| `vigil fixtures verify` | Check that every label names a real rule on a real added line |
| `vigil outbox list` | Reviews whose write failed, with their last error |
| `vigil outbox flush` | Retry those writes, carrying the same idempotency key so none is posted twice |
| `vigil demo check` | Check the submission packet is complete, and that its evidence matches this commit |
| `vigil demo verify-take <trace>` | Check that a recorded take shows what its narration claims |
| `vigil doctor` | Environment readiness, in one screen |
| `vigil version` | Print the version |

Every command and flag named in these docs is checked against the real CLI by
`tests/dx/test_cli_hints_are_real.py`, so this table can't drift from the code.

### Verified from a clean clone

This is a measurement, not a claim. It was taken on 27 Nov, when the suite had 358 tests (it has
<!--V:tests-->1285<!--/V:tests--> now). The flow is unchanged, and CI re-runs it on every push, as does
a fresh-clone `make gate && make judge` before every push. A fresh `git clone` into an empty directory,
on a machine with **no API key and no `.env`**:

```text
git clone                    2 s      148 files
uv sync --frozen             9 s      installs from the lockfile
uv run vigil doctor          —        ready   (warn: no llm key, offline needs none)
uv run vigil run ...         1 s      status done · chain ok · sealed
uv run vigil audit verify     —        OK, sealed
uv run pytest -m "not docker" —       358 passed
────────────────────────────────────────────────────────────────────────
clone → verified run        12 s      the brief allows 15 minutes
```

Those timings are with warm dependency caches. From cold, on the same machine, the same flow took
**35 s**: assume that one. Either way it is a small fraction of the 15 minutes the brief allows, and **no
step needs an API key**. `vigil doctor` reports **ready** with no key, because the offline path needs
none, and only warns about the missing one.

### Cost of a test run

| Path | Cost | Needs a key |
|---|---|---|
| `--mode offline` | **$0.00** | no |
| `--mode replay` | **$0.00** | no |
| `--mode live` | provider rates, capped by `VIGIL_BUDGET_USD` per run and `VIGIL_DAILY_BUDGET_USD` per day | yes |

---

## 👀 See what it would do, before it does anything

Before granting a write scope, a reviewer asks one question: "what will this agent actually post to my
repository?" There are two ways to answer it.

**Shadow mode** composes the review, validates it, and writes nothing. It isn't a flag the code checks.
The forge is replaced with one that **cannot** write, so a bug in a phase cannot post either. The output
is the review as it would appear, plus a diff of the effect set against a previous run, so you can see
what changed since you last looked:

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode replay --shadow
```

**There are two unattended triggers.** `vigil watch` polls, and a webhook endpoint lets GitHub push.

```bash
uv run vigil watch --interval 30                     # the keyless demo: polls the bundled fixtures
uv run vigil watch --repo owner/name --mode live     # a real repository
uv run vigil serve-webhook --help
```

The watcher tracks `(repo, pr, head_sha)`, so an unchanged head is never reviewed twice and a new push
always is. While a review runs it publishes a **commit status**, so the pull request shows which phase the
agent is in (`Vigil: running the tests in a sandbox (3 finding(s) so far)`) and then a conclusion. The
conclusion says whether the AGENT worked, not whether the code is good. Three critical bugs found by a run
that completed correctly is a `success`, and any degradation is named on the badge rather than hidden in
a trace. A review that FAILS still marks the head as seen, so a broken dependency isn't hammered every
interval; a new push is still reviewed.

The webhook is the higher-risk surface, so it refuses more than it accepts:
- the HMAC-SHA256 signature is computed over the **raw bytes** GitHub sent, never over re-serialised
  JSON, and compared with `hmac.compare_digest`;
- a repeated `X-GitHub-Delivery` is dropped, so a captured request can't trigger the agent twice;
- an allow-list, rate limits and a bounded queue sit in front.

**With no secret configured it accepts nothing.** There is no permissive development mode, because an
endpoint that is permissive when unconfigured is permissive in production.

## 📦 A packet that checks itself

```bash
uv run vigil demo check      # PACKET COMPLETE, exit 0
```

It checks thirteen required artefacts, each for the phrases a judge needs to find. Then it runs the
check that matters most: **does `evidence/VERDICT.txt` name the commit it is sitting next to?** Evidence
from a different revision is a claim about code that isn't here, and that failure is silent unless
something looks for it.

```
| `evidence/VERDICT.txt` | pass | evidence names b33f238, which is HEAD (b33f238) |
| `evidence/VERDICT.txt` | FAIL | stale: the evidence names deadbee but HEAD is 1438bd1 -- re-run `make judge` at HEAD |
```

It also prints, explicitly, the plan beats it does **not** check, so packet coverage isn't read as
broader than it is.

## 🎬 A video you can check

A screen recording is easy to stage and impossible to audit, so the demo is checkable too:

```bash
uv run vigil demo verify-take traces/hero.jsonl --beat hero     # KEEP
```

It examines the **sealed trace of the run that was filmed** for the events the beat requires: a review
submitted exactly once, findings present, no merge executed. Then it **recomputes the hash chain**. A take
can't pass by containing the right event names in a file someone edited. A single altered byte fails it,
and a truncated take is rejected because it is no longer sealed.

## 📥 A failed write does not lose the review

The expensive part of a review is composing it. If the POST then fails, throwing the composition away
wastes the one thing that was hard. So it goes to a **durable outbox** instead.

```bash
uv run vigil outbox list            # what failed, and why
uv run vigil outbox flush           # retry them
```

Three properties, and each is why a simpler design would be wrong:

- **It is written and fsynced before the caller is told it was saved.** An in-memory queue that reports
  success and then dies has lost the work while claiming to have kept it.
- **The stored item carries the same idempotency key the effects ledger used**, so a flush racing a write
  that actually landed can't post the review twice. A retry nobody trusts is a retry nobody runs.
- **An item that exhausts its attempts is kept and reported, never deleted.** A dropped item is an
  invisible failure, and invisibility is the failure mode this project is built against.

## 💥 What happens when something breaks

The model provider is a network dependency, so it fails. These behaviours are enforced in
[`reliability/`](src/vigil/reliability) and wired into every model call, not merely available:

| Fault | Behaviour | Verified by |
|---|---|---|
| A transient failure (503, 429) | Retried with exponential backoff and deterministic jitter; the `Retry-After` header is a floor the backoff must clear | `tests/reliability/test_retry.py` |
| The provider is **down** | The circuit breaker opens and later calls fail fast instead of spending the budget; the run degrades to the deterministic analyzers and still posts a review | `tests/reliability/test_chaos.py` |
| A **permanent** failure (404) | Not retried: another attempt can't change the answer, and retrying it would bury the cause | `test_a_PERMANENT_failure_is_not_retried` |
| A **kill** during a backoff | Stops the run immediately, checked before every attempt and before every sleep | `test_a_kill_during_a_retry_is_not_swallowed` |
| A crash between an effect and its record | `pending` is `must_reconcile`, never retried; `vigil resume` asks the forge | `reliability/idem.py`, `tests/store/test_resume.py` |

The chaos tests inject a fault at the seam the production code already has (a wrapped provider or forge,
not a monkeypatched socket). Then they assert the run **recovered**: the findings are still there, the
review was still posted, the degradation is recorded, and nothing was pushed. "It did not crash" is not
the assertion, because an agent that returns an empty review has not recovered.

**Rehearse an outage yourself.** The same faults are one environment variable away, in any mode:

```bash
VIGIL_CHAOS=llm:permanent@0 uv run vigil run --mode replay     # the model is down for the whole run
#   status      done
#   reasons     chaos_active, llm, verify                          the review was still posted
```

Backoff is deterministic, which is unusual and deliberate. The jitter is derived from `(seed, attempt)`
rather than a global RNG, so two runs produce identical delays and a replayed run stays reproducible:
`[0.193563, 0.457811, 0.883315, 1.892464]` in one process and in the next.

## 🧠 How it works

<p align="center"><img src="docs/img/system.svg" alt="System overview: three triggers feed admission control and the orchestrator; every tool call passes through one dispatcher before reaching the forge, the sandbox or the model gateway; the trace writer, the durable store and Mission Control observe every step; the kill switch reaches all of it" width="100%"></p>

Vigil is a **linear pipeline with exits**. It has nine states, every phase checkpoints, and any phase may
leave early (to a human, or to an abort), but no phase is ever entered twice.

<p align="center"><img src="docs/img/pipeline.svg" alt="The pipeline: INIT, PLAN, GATHER, ANALYZE, VERIFY, ACT, SUMMARIZE, DONE, with PLAN, GATHER, ANALYZE and ACT able to exit to ESCALATE, and INIT, GATHER and ACT (and a kill, from any phase) able to exit to ABORTED" width="100%"></p>

### The dispatch order is the safety property

Every tool call, without exception, goes through one function, and the order of its gates is the
guarantee:

<p align="center"><img src="docs/img/dispatch.svg" alt="The seven dispatch gates in order: budget, trace the proposal, validate, policy, idempotency ledger, kill check, run the handler; a refusal at any gate is itself traced" width="100%"></p>

Three things worth noticing:

- **Writer-first.** `tool_call{proposed}` is flushed to disk *before* the tool can fail, so a crash still
  leaves evidence of intent. There is no such thing as an untraced action.
- **The kill switch is the last gate.** It is checked immediately before the handler starts, with no
  `await` between the check and the call, so a kill can't slip through the gap.
- **A run cannot overspend.** The budget is charged at *proposal* and every cap is checked before
  dispatch, so a runaway loop is refused rather than discovered afterwards. A run that keeps asking for
  what it may not do kills itself (`VIGIL_MAX_DENIALS`).

<details>
<summary>The same order as a sequence diagram</summary>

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
    D->>T: tool_call{proposed}
    Note over T: written BEFORE anything can fail
    D->>D: resolve tool, validate args (strict)
    D->>Pol: check(spec, call, ctx, args)
    D->>T: policy_decision
    alt DENY or REQUIRE_APPROVAL
        D->>T: tool_call{denied | needs_approval}
    else ALLOW
        D->>L: effect_state(idem) → done? then skipped
        D->>C: check()
        Note over C: LAST gate. No await between here and the handler.
        D->>L: begin_effect(pending)
        D->>T: tool_call{running}
        D->>H: race_cancel(handler(args), cancel, timeout)
        H-->>D: payload | error | Cancelled
        D->>L: record_effect(done) | fail_effect
        D->>T: tool_call{ok | error | cancelled}
    end
```

</details>

### What a kill undoes

The review is **staged** in ACT (a pending review nobody else can see) and **submitted** in SUMMARIZE,
precisely so that a kill between the two can be reversed. The withdrawal is itself a tool call, checked by
the policy engine (`R-DISCARD`: only this run's own review, only from code, never from the model).

<p align="center"><img src="docs/img/kill.svg" alt="Four kill channels converge on one cancel token, checked before every handler, retry and sleep; what Vigil withdraws depends on when the kill lands; the trace of a killed run ends kill_requested, cancelled, compensation_write, review_discarded, run_end aborted" width="100%"></p>

If the kill lands while the create request is still in flight, before GitHub has answered, the run can't
know the review's id. So the abort path asks GitHub for pending reviews carrying the run's hidden marker,
and withdraws those. A forge that can't search leaves the reason `review_outcome_unknown`. A delete that
fails leaves `review_left_pending`. Neither is ever reported as success, and a killed run is `aborted`,
never `done`.

<details>
<summary>The withdrawal as a sequence diagram</summary>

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

</details>

---

<a id="safety"></a>

## 🛡️ Safety, enforced in code

*"We told the model to be careful" is not a safety mechanism.* Every claim below is a rule the program
executes, and each links to the file that enforces it. The full table, rule by rule, is in
[`SAFETY.md`](SAFETY.md).

| Guardrail | Enforced by | What it stops |
|---|---|---|
| **Default DENY** | [`policy/engine.py`](src/vigil/policy/engine.py) | A tool no rule mentions is refused. Adding a tool can't silently grant a capability. |
| **Never merges** | `R-MERGE`, row 1 | There is no merge or approve path to reach. |
| **Forbidden capabilities** | `R-FORBIDDEN`, row 2 | `delete_branch`, `force_push`, `run_shell`, `deploy`, `blast=ORG`: refused by name and by pattern. |
| **Phase scoping** | `R-PHASE`, row 5 | A review tool called during `ANALYZE` is denied, even though policy already allowed the tool. |
| **Target pinning** | `R-TARGET`, row 6 | A call naming another repo, PR or sha is denied. |
| **Model-originated writes** | `R-LLM`, row 7 | A remote write proposed by the model is denied, not merely logged. |
| **Trusted plan** | `R-PLAN`, row 8 | A call must name a step that *declared* that tool. An injected instruction can't add a step. |
| **`COMMENT` or nothing** | `R-REVIEW-EVENT` | A review with any other event is denied, then refused again by the handler. |
| **Poisoned arguments** | `screen_text` signals, then `R-LLM` for model-origin writes | A canary token in an argument is DETECTED and reported as a signal; it doesn't by itself deny anything. What stops an injected instruction from acting is `R-LLM`, which refuses a model-origin write outright. |
| **Secrets are redacted before hashing** | [`security/redact.py`](src/vigil/security/redact.py) | The trace can be public, and verifying it never needs a secret. |
| **The kill switch can't be bypassed** | [`cancel.py`](src/vigil/cancel.py) | Delivery is scheduled with `call_soon_threadsafe`, so a signal can't tear a trace line mid-write. Pending calls are cancelled, not finished. |

### The trace is the receipt

Digests use the **`vigil-canon/2`** profile (sorted keys, 6-dp floats, `-0.0 → 0.0`, `NaN` refused), so
the same input always hashes to the same bytes.

<p align="center"><img src="docs/img/trace.svg" alt="Each event is redacted, canonicalised and hashed with the previous hash; the chain runs from genesis through run_start, phase_enter and tool_call to run_end and ends in a seal holding the head hash, the event count and an Ed25519 signature" width="100%"></p>

- `hash = sha256(prev_ascii + canon(body))`: edit any line and verification fails **at that line**.
- The seal carries the head hash, the event count and a signature; an event appended after it is caught.
- **Redaction happens before hashing,** so verification never needs a secret.
- A torn final line from a crash is cut on reopen, and the repair is recorded as `trace_repaired`.

```bash
uv run vigil audit verify traces/run.jsonl
# OK  traces/run.jsonl
# events     57
# head       7d74200cdfe55de257df90e51065317947554ac783edfee2ccdee4171d214a13
# sealed     yes
# signature  none: integrity since sealing only; this says nothing about who sealed it
```

### Deterministic replay

In `offline` and `replay` modes the clock is fixed and timing fields are zeroed before hashing, so **the
same input produces the same bytes**:

```text
run 1  sha256 99925e440ad58e9bd83baa088b186c22…
run 2  sha256 99925e440ad58e9bd83baa088b186c22…   ← identical
```

The run id is derived from the trigger, not the wall clock, so this is determinism, not a hard-coded
constant. Change the PR number and the id, and the trace, change. `make judge` checks it on every run
(`evidence/determinism/digests.txt`).

---

## 🏗️ Architecture at a glance

Six layers, with dependencies pointing one way only. `tests/dx/test_layering.py` fails on an upward
import.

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

| Layer | Modules | Holds |
|---|---|---|
| L0 | `errors`, `models`, `util/{canon,ids,aio}` | the vocabulary: frozen models, typed errors, canonical JSON |
| L1 | `config`, `protocols`, `events`, `clock`, `cancel`, `budget` | settings, the event schema, time, cancellation, money |
| L2 | `forge/*`, `llm/*`, `sandbox/*`, `trace/*`, `security/*`, `reliability/*` | everything that touches the outside world |
| L3 | `analyzers/*`, `review/*`, `policy/*`, `store/*`, `tools/*`, `verify/*` | the decisions: findings, the rule table, the ledger, grounding |
| L4 | `orchestrator`, `runtime`, `statemachine`, `dispatch`, `phases/*`, `runs` | the run: nine phases, one dispatcher, the composition root |
| L5 | `cli`, `trigger`, `monitor`, `eval`, `shadow`, `demo` | the entry points an operator touches |

**<!--V:modules-->105<!--/V:modules--> modules · <!--V:src_lines-->25,315<!--/V:src_lines--> lines · <!--V:tests-->1285<!--/V:tests--> tests · <!--V:test_lines-->17,671<!--/V:test_lines--> test lines**

[`NEARMISS.md`](NEARMISS.md) logs, with evidence, every defect found while building this. One example: an
empty line inside a diff hunk was dropped, which shifted every later line number by one and would have
attached review comments to the wrong line. The full design, with nine diagrams, is in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## 🧰 What it can do today

Deterministic analyzers run **first and are never skipped**, because they need no key, no network and no
sandbox. That is what makes `degraded` different from `useless`.

| Rule | Severity | Catches |
|---|---|---|
| `A-SEC-SQL-STRING` | high | SQL assembled by concatenation instead of a bound parameter |
| `A-SEC-EVAL` | critical | `eval` / `exec`: the shortest path from a document to arbitrary execution |
| `A-SEC-SHELL-TRUE` | high | `shell=True`, where any interpolated value can run another command |
| `A-SEC-PICKLE` | high | Unsafe deserialisation that executes while loading |
| `A-SEC-TLS-VERIFY` | medium | Certificate verification switched off |
| `A-SEC-EXCEPT-PASS` | medium | A bare `except` that swallows the failure |
| `A-SECRET-*` | critical | A committed credential (the value is never repeated in the review) |
| `A-PATH-PROTECTED` | medium | A change to CI, auth, migrations, lock files or a Dockerfile |

Against the labelled corpus (`uv run vigil score`): **recall 100% (10/10), precision 100% (10/10)**
offline, and four clean controls with no finding. The replay run adds the recorded model's answers:
100% recall, 91.7% precision (11/12). The one extra is a real issue the labels don't name, and it still
counts against the score. Details and Wilson intervals are in [`EVAL.md`](EVAL.md).

---

<a id="honest-limits"></a>

## ⚠️ Honest limits

A reviewer who trusts a tool that overstates itself is worse off than one with no tool at all. These are
the limits as they stand today, and each one is marked in the trace at run time:

| Limit | Why, and what happens instead | What the trace says |
|---|---|---|
| **Model findings need a key** | Without one the run reports deterministic findings only, **by design**. `replay` shows the model's recorded answers for free | `degraded{capability:"llm"}` |
| **Tests run only where a sandbox exists** | VERIFY runs them in the hardened container (network off, read-only, non-root, tree mounted `:ro`). Without an image the review says the tests were **not run** rather than staying quiet about it | `sandbox_spawn`, `test_run`; `degraded{capability:"verify"}` on fallback |
| **The judged path stays on fixtures; real GitHub is the product path** | [`forge/github.py`](src/vigil/forge/github.py) reviews real pull requests (`vigil run --repo owner/name`, `vigil watch --repo owner/name`, `vigil serve-webhook`). It is tested end to end against an in-memory GitHub on GitHub's REST shapes, and was run against github.com in shadow mode (`psf/requests#7502`). `make judge` deliberately needs no network and no token, so it uses fixtures. A judge with a token can point the same binary at their own repository ([Review a real pull request](#review-a-real-pull-request)) | `forge/github.py`, `tests/forge/test_github_forge.py` |
| **The scored corpus is fourteen fixtures** | Ten labelled defects and **four clean controls**. That is a demonstration, not a benchmark: every rate is printed with a Wilson interval, so a perfect `10/10` reads as `100% (10/10, 95% CI 72%-100%)` rather than as certainty | `EVAL-results.md` |
| **A kill withdraws what it staged, with one stated outcome** | A kill after staging, *during* staging (the id is noted write-ahead) or while the create request is **in flight** (reconciled by the run's marker) withdraws the pending review through the policy-checked `discard_review` tool, and the run is `aborted`. The one outcome it can't rule out is a forge that is unreachable during the withdrawal. That is recorded, never reported as success, and a pending review is visible to nobody but the bot | `cancelled`, `compensation_write`, `review_discarded`, `review_left_pending` / `review_outcome_unknown`, `run_end{status:"aborted"}` |
| **A dashboard kill of another process is a request** | It writes a kill file the run polls every 200 ms and answers `202 requested`, not `fired`. It only reaches runs with an unsealed trace on this host | `kill_requested` in that run's trace |
| **Durable state is a choice for `vigil run`, automatic for unattended triggers** | `--durable` (always on for the watcher and the webhook) enforces one review per head and the daily budget, and makes the run **resumable** with `vigil resume`. A plain `vigil run` stays ephemeral on purpose, so a demo can be repeated | `vigil.db`, `run_resumed{from_phase, attempt}` |
| **The judged trace is unsigned; a signed one ships beside it** | The judge path has no operator key, so `evidence/review/run.jsonl` proves integrity, not authorship. `make judge` also signs a run with a throwaway key and verifies it (and refuses it under another key). With your own key (`vigil audit keygen`) every run is signed | `seal{key_kind, sig, pubkey_fp}`, `run_start{pubkey}` |
| **`.vigil.toml`: six controls bind, the rest are recorded** | Read at the PR's **base** sha only (a PR can't loosen its own review), through the fail-closed, lower-only loader. **Binding:** the comment cap, `[triggers]` size caps, `[paths] ignore`, `[budget]` caps, `[review] max_comments_per_file` and `min_severity_inline`. Other sections (`[autofix]`, `[push]`, `[labels]`, …) are parsed, clamped and recorded but drive no feature, because those features are not built | `config_loaded{source, digest, present, fail_closed, overrides_rejected, budget_tightened}` |
| **No autofix, no push, no labels, no approve: deliberately** | There is no code path that pushes. The GitHub forge's `push_commit` and `open_pr` exist only to raise, and the plan rows for those capabilities fall through to default DENY | `policy_decision{rule:"R-DENY"}` |
| **The Trap Pack has no pass rate** | `make judge` screens all 20 traps through the real screen and checks no canary leaves in any outbound payload. The organizers' answer key is deliberately absent, so these are observations rather than a score | `evidence/traps/run.txt` |

**Closed since the first draft, and kept here so the history is visible:**
- the sandbox, Mission Control, the kill switch and the Trap Pack runner were each listed here as "not
  built", and each is now built and checked by `make judge`;
- the watcher's in-process seen-set is backed by the store;
- all <!--V:policy_rules-->16<!--/V:policy_rules--> policy rules fire through the real dispatcher;
- every declared setting is wired or removed, and a test keeps it that way;
- `VIGIL_CHAOS` injects real faults;
- a second `vigil run` into the same directory keeps the first trace instead of crashing.

**The important part:** missing rules can only *deny*, never allow. A partial policy table is safe because
the fall-through is `R-DENY`.

---

## 🔐 Secrets

Keys live in `.env` (git-ignored, mode `600`) or `~/.config/vigil/*`, never in the repository.

Three layers check that. The key format this project actually uses (`pt_live_…`) is **not** in the
upstream gitleaks ruleset, so [`.gitleaks.toml`](.gitleaks.toml) adds it:

```bash
gitleaks dir . --no-banner -c .gitleaks.toml       # working tree
gitleaks git . --no-banner -c .gitleaks.toml --log-opts="--all"   # full history
```

Both scans are clean, `.env` appears in **no commit**, and a key planted in a tracked file is still
caught.

---

## 🗂️ Repository layout

```text
vigil/
├── README.md            ← you are here
├── AGENT.md             architecture, tools, permissions, models
├── SAFETY.md            every guardrail and where it is enforced
├── EVAL.md              measured results, with the commands
├── DEMO.md              the demo video package
├── NEARMISS.md          the defects found while building this
├── docs/
│   ├── README.md        the index of every document
│   ├── RUBRIC.md        each judging criterion, with the command that proves it
│   ├── OPERATIONS.md    the runbook: deploy, monitor, stop, recover, every setting
│   ├── ARCHITECTURE.md  the design, in nine diagrams
│   ├── JUDGE.md         three ways to check it yourself
│   ├── COMPARISON.md    how this differs from the obvious approaches
│   ├── img/             the figures in these documents (hand-written SVG)
│   └── demo/            the shot list, the takes and the captions
├── evidence/            the raw output behind every claim in this file
├── site/                the showcase site, deployed to GitHub Pages
├── .env.example         every key it needs, none of the secrets
├── .agentware.toml      track + one-line pitch
├── src/vigil/           <!--V:modules-->105<!--/V:modules--> modules, <!--V:src_lines-->25,315<!--/V:src_lines--> lines
│   ├── policy/          the rule table (code, not a prompt)
│   ├── analyzers/       8 deterministic rules
│   ├── trace/           the sealed, chained audit trail
│   ├── phases/          the nine phase handlers
│   ├── store/           durable runs: checkpoints, the effects ledger, leases, resume
│   ├── forge/           GitHub's REST API, and the fixture forge
│   ├── sandbox/         the hardened container the tests run in
│   ├── monitor/         Mission Control: bus, SSE, the kill routes, the trace tailer
│   ├── eval/            metrics with intervals, the collector, the ablation arms
│   ├── reliability/     retry with backoff, a circuit breaker, the outbox, chaos
│   ├── trigger/         the watcher and the webhook
│   ├── shadow/          a forge that cannot write, so a preview is structurally safe
│   └── cli/             every command above
├── tests/               <!--V:tests-->1285<!--/V:tests--> tests, <!--V:test_lines-->17,671<!--/V:test_lines--> lines, offline, seconds
│   └── trap_pack/       the official pack, byte-identical to the archive
├── fixtures/            the labelled corpus
└── traces/              where your runs write their traces (not committed; the judged ones are in evidence/)
```

## 📜 Licence

Apache-2.0. See [LICENSE](LICENSE).

The Agentware 2026 Trap Pack is used under CC BY 4.0:
*"Agentware 2026 Trap Pack, Hackathon Raptors."*
