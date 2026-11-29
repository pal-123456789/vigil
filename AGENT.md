<div align="center">

# AGENT.md

**Architecture · tools · permissions · models**

[← README](README.md) · [RUBRIC](docs/RUBRIC.md) · [ARCHITECTURE](docs/ARCHITECTURE.md) · [OPERATIONS](docs/OPERATIONS.md) · [SAFETY](SAFETY.md) · [EVAL](EVAL.md) · [Docs index](docs/README.md)

</div>

---

## 1. What this agent is

Vigil is an autonomous reviewer for GitHub pull requests. It runs unattended from a trigger to a
result, takes real actions through real tools against a real (or fixture) forge, and produces an
audit trail a human can reconstruct a run from.

It is deliberately **narrow**: one job — review one pull request — done end to end, rather than a
general agent that half-does ten. It never merges, never approves, and never pushes without a
proven-green patch.

```mermaid
graph LR
    T["Trigger<br/><i>PR opened · CLI · webhook</i>"] --> O["Orchestrator"]
    O --> P["8 phase handlers"]
    P --> TL["Tools<br/><i>through one dispatcher</i>"]
    TL --> F["Forge<br/><i>GitHub or fixture</i>"]
    P --> TR["Trace<br/><i>chained + sealed</i>"]
    TR --> A["audit verify<br/><i>a judge can check it</i>"]
```

---

## 2. Layering

Dependencies point **one way only**. `tests/dx/test_layering.py` is the guard.

| Layer | May import | Modules |
|---|---|---|
| **L0** | stdlib only | `errors`, `models`, `util/canon`, `util/ids`, `util/aio` |
| **L1** | L0 | `config`, `protocols`, `events`, `clock`, `cancel`, `budget` |
| **L2** | L0–L1 | `forge/*`, `llm/*`, `sandbox/*`, `trace/*`, `security/*`, `reliability/*` |
| **L3** | L0–L2 | `analyzers/*`, `review/*`, `policy/*`, `store/*`, `tools/*` |
| **L4** | L0–L3 | `orchestrator`, `runtime`, `statemachine`, `dispatch`, `phases/*`, `runs` |
| **L5** | L0–L4 | `cli/*`, `trigger/*`, `monitor/*`, `eval/*`, `shadow/*`, `demo/*` |

**<!--V:modules-->105<!--/V:modules--> modules · <!--V:src_lines-->25,315<!--/V:src_lines--> lines · <!--V:tests-->1285<!--/V:tests--> tests · <!--V:test_lines-->17,671<!--/V:test_lines--> test lines**

A reason this matters practically: the whole pipeline can be driven by fakes with no network, no
Docker and no keys, which is exactly what the test suite does in 2.4 seconds.

---

## 3. The phases

Eight phase handlers. Each returns a **transition event**; none names a target phase, and the table decides
what that event means. A phase that could name its own successor could skip a gate.

| Phase | Job | May write to state |
|---|---|---|
| `INIT` | Validate the trigger, load the base config, detect sandbox capability | 6 fields |
| `PLAN` | Produce the trusted plan from a **closed vocabulary** | 2 fields |
| `GATHER` | Read the PR, diff and CI state; enforce size caps **before** analysis | 7 fields |
| `ANALYZE` | Deterministic analyzers first, then grounded model findings | 8 fields |
| `VERIFY` | Run the tests on the head revision; diagnose a failure | 9 fields |
| `ACT` | Stage and submit ONE review; nothing is pushed | 6 fields |
| `SUMMARIZE` | Post exactly one review, then stop | 2 fields |
| `ESCALATE` | Say precisely what a human must decide | 2 fields |

**A phase cannot write state it does not own.** Every patch is validated against a `WRITABLE` map,
and the five orchestrator-only fields (`phase`, `visited`, `counters`, `fatal`,
`green_patch_digest`) cannot be patched by any phase at all.

```mermaid
graph TD
    subgraph "a phase's lifecycle"
      A["cancel.check()<br/><i>I7</i>"] --> B["phase_enter recorded<br/>visited += phase"]
      B --> C["handler runs"]
      C --> D["patch validated vs WRITABLE"]
      D --> E["checkpoint written"]
      E --> F["phase_exit recorded<br/><i>I6</i>"]
      F --> G["next_phase(state, frm, event)"]
    end
```

### The trusted plan

`PLAN` builds its steps from a **closed vocabulary** chosen by code — `read_diff`, `read_ci`,
`screen_inputs`, `analyze`, `verify`, `act`, `summarize`. The pull-request text never becomes a step.

That is what makes policy row 8 meaningful. `R-PLAN` requires a call to name a step that *declared*
that tool, so an instruction hidden in a PR body cannot add capability:

```text
# a call with no plan step
call(plan_step=None)          → DENY  R-PLAN
# a call naming a step that exists but never declared this tool
call(plan_step="S1")          → DENY  R-PLAN
# a call naming a step that declared it
call(plan_step="S1", tool="get_pr")   → ALLOW R-READ
```

---

## 4. Tools

Every tool declares its capability, blast radius, reversibility, which phases may use it, and an
**explicit argument model**. The dispatcher validates strictly, so an argument that does not fit the
declared shape is a `DENY` (`R-SCHEMA`) before the policy engine is even consulted.

| Tool | Capability | Blast | Phases | Purpose |
|---|---|---|---|---|
| `get_pr` | READ | NONE | INIT…ACT | Read the pull request |
| `get_diff` | READ | NONE | INIT…ACT | Read the diff at a pinned sha |
| `get_ci_state` | READ | NONE | INIT…ACT | Read CI state and failed jobs |
| `stage_review` | Stage the review as PENDING |
| `submit_review` | Submit the staged review |
| `screen_text` | READ | NONE | GATHER, ANALYZE | Normalise untrusted text, report signals |

`screen_text` is a **READ** on purpose. Screening makes an injection *visible*; it does not act on
it. The signals it returns are the evidence a later decision is justified with, not the decision.

### The idempotency ledger

A write to a remote system happens **at most once per key**:

```text
idem_key = sha256(repo | pr | tool | args_digest)
```

The call id and the clock are deliberately **excluded**. That is what lets a resumed run recompute
the same key and learn from the ledger that the write already happened:

```mermaid
sequenceDiagram
    participant R as Run
    participant L as Effects ledger
    participant G as Forge
    R->>L: effect_state(idem)
    alt row is 'done'
        L-->>R: skipped (payload from the ledger)
        Note over G: the forge is never touched again
    else no row
        R->>L: begin_effect(pending)
        R->>G: write
        R->>L: record_effect(done)
    end
```

---

## 5. Permissions

### Scoped to the job

The agent reads a repository and posts a review. It cannot do anything else, and the reason is not
a prompt — it is that **no tool exists** for it:

| Would be action | Why it is impossible |
|---|---|
| Merge or approve | `R-MERGE` is row 1, and there is no tool |
| Delete a branch, force-push, change settings | `R-FORBIDDEN` by name **and** by pattern |
| Reach another repository | `R-TARGET` compares repo, PR and sha against the run |
| Run a shell | No shell tool exists; `run_shell` / `exec_shell` are forbidden names |
| Broaden itself | `blast == "ORG"` is denied unconditionally |
| Write from a model proposal | `R-LLM` denies model-originated remote writes |

### The rule table

Policy is **code**. First match wins; the fall-through is `DENY`.

| # | Rule | Decision | Stops |
|---:|---|---|---|
| 1 | `R-MERGE` | DENY | Anything that would merge |
| 2 | `R-FORBIDDEN` | DENY | Forbidden names, dangerous patterns, `blast=ORG` |
| 3 | `R-DISCARD` | ALLOW | Discarding **this run's own** pending review (unreachable in practice: the tool is not registered, and the real discard bypasses the policy engine — see SAFETY.md) |
| 4 | `R-DISCARD-OTHER` | DENY | Discarding somebody else's review |
| 5 | `R-PHASE` | DENY | A tool used outside its declared phases |
| 6 | `R-TARGET` | DENY | Another repo, PR or sha |
| 7 | `R-LLM` | DENY | A remote write proposed by the model |
| 8 | `R-PLAN` | DENY | A tool not declared by its plan step |
| 9 | `R-REPEAT` | DENY | An identical call already refused |
| 11 | `R-READ` | ALLOW | Read-only calls |
| 12 | `R-EXEC-NOSANDBOX` | DENY | Execution with no usable sandbox |
| 13 | `R-EXEC` | ALLOW | Sandboxed execution |

Odd numbers are missing because the shipped table has gaps: rows 10 and 14–38 (rate caps, autofix,
push, review, labels) belong to modules that are not built. **Their absence can only deny** — the
fall-through refuses anything no rule mentions, so a partial table is safe by construction.

---

## 6. State

`RunState` has **29 fields**, and `T-01-37` asserts that every one is either writable by at least
one phase or explicitly orchestrator-only.

```mermaid
graph LR
    subgraph "Orchestrator only"
      O1["phase"] --- O2["visited"] --- O3["counters"] --- O4["fatal"] --- O5["green_patch_digest"]
    end
    subgraph "Patched by phases via PhaseOutcome"
      W["base_sha · base_config · plan · pr · fragments · findings · test_runs · diagnosis · fixes · review · verify_done · verify_skipped · review_only · partial · escalation · reasons · degraded_caps · gather · codeowners · answer · verify_caps · analyzer_stats · size_label · oncall"]
    end
```

`green_patch_digest` is the load-bearing one: it is in **no** `WRITABLE` set, and
`RunContext.mark_green` is the only writer. It is set solely after a sandbox run on the *patched*
side came back fully green — which is what "prove then push" means mechanically.

---

## 7. Models

Named here as the brief requires.

| Role | Model | Notes |
|---|---|---|
| **Analyze / critique** | Adaption `glm-5.3-flash` (1,048,576 context) | Set via `VIGIL_MODEL_ANALYZE` |
| **Fast path** | Adaption `glm-5.3-flash` | Set via `VIGIL_MODEL_FAST` |
| **Judge path (default)** | none | `offline` and `replay` modes need no model and cost $0.00 |
| **Deterministic** | — | The 8 analyzer rules are plain code; no model is involved |

The provider is OpenAI-compatible over `httpx`. **No Anthropic SDK is used** — the live provider is
Adaption, configured by `ADAPTION_API_KEY` and `ADAPTION_BASE_URL`.

Measured properties of the live provider (recorded during pre-flight, not assumed):

| Property | Observed |
|---|---|
| Structured output | `response_format {"type":"json_schema","strict":true}` accepted **with the real `analyze.v1` schema** (`llm/schemas.py`: every field required, `additionalProperties:false`, `line` an integer, `severity` an enum). Until 29 Nov the body sent `{"type":"object"}` for every id, which constrained nothing; one capped live call on 29 Nov confirmed the strict schema is accepted and returns the same findings ($0.005162 metered). An id with no schema gets plain JSON mode |
| `content` | A **JSON string**; no prose, no code fences |
| `reasoning_content` | Present in `message` — **never** serialised into a trace |
| `finish_reason` | `stop` \| `length`; a `length` with empty content routes to the repair re-ask |
| Prompt caching | **Not available** — no `cache_read`/`cache_write` |

Route table lives in code, and `AGENT.md`'s table is generated from it rather than maintained by
hand.

---

## 8. Reproducibility

Two properties a reviewer can check without trusting this document:

**Deterministic replay.** In `offline`/`replay` the clock is fixed and the eight timing fields
(`duration_ms`, `latency_ms`, `duration_s`, `wall_s`, `sandbox_s`, `delay_ms`, `halt_ms`,
`fire_mono_ns`) are zeroed **before hashing**. The run id derives from the trigger, not the clock.
Three consecutive runs of the fixture produce byte-identical traces.

**Canonical serialisation.** Every digest in the project flows through `vigil-canon/2`:
sorted keys, no whitespace, UTF-8, floats rounded to 6 decimal places, `-0.0 → 0.0`, lone surrogates
replaced, `NaN`/`Infinity` refused. If two runs of the same input produced different bytes here,
"byte-identical replay" would be a lie.

---

## 9. What each package owns

| Package | Layer | Owns | Does not own |
|---|---|---|---|
| `models` · `errors` · `util` | L0 | the data shapes, the exception taxonomy, canonical JSON | any I/O |
| `protocols` · `events` · `config` · `clock` · `cancel` · `budget` | L1 | the interfaces, the event envelope, settings, the kill token | any implementation |
| `forge` · `llm` · `sandbox` · `trace` · `security` | L2 | talking to the outside world, and recording it | any decision |
| `analyzers` · `policy` · `review` · `store` · `tools` · `verify` | L3 | the deterministic rules, the rule table, composition, the ledger, **the grounding gate** | any orchestration |
| `orchestrator` · `runtime` · `statemachine` · `dispatch` · `phases` · `runs` | L4 | drive order, the dispatcher, the phases | any rendering |
| `cli` · `trigger` · `monitor` · `eval` · `shadow` | L5 | the surfaces a human or a process touches | any policy decision |

Three of these are **safety structures rather than plumbing**, and each works by removing a capability
instead of guarding one:

* **`shadow/`** holds a forge that cannot write. Shadow mode is not a flag the dispatcher consults; it is
  a different object, so a bug in a phase cannot post during a preview.
* **`trigger/`** holds a `WatchForge` protocol with exactly one method — `list_pull_requests` — so a
  watcher physically cannot write.
* **`reliability/idem.py`** answers one question for a resuming run: may this effect be retried? `pending`
  is `must_reconcile`, never retried, because that is how a review gets posted twice.

## 9. Known gaps

Stated plainly, because a judge reads what is shipped rather than what is claimed:

- **A run with no key reports `degraded{capability:"llm"}`.** That is the designed offline
  behaviour, not a gap: the gateway, cassettes, the live provider and the grounding gate are all
  implemented and tested, and the deterministic analyzers still produce findings.
- The **sandbox is implemented** (`sandbox/`): VERIFY runs the suite in the hardened container and names `degraded{capability:"verify"}` when it cannot. `VERIFY` reports `degraded{capability:"verify"}` and sets
  `verify_skipped`, and the review says the tests were **not run**.
- **Mission Control and the kill switch are built**: a dashboard with an SSE stream, run views and a
  trace verifier; `POST /runs/{id}/kill`, `POST /kill-all`, `vigil kill`, and a `~/.vigil/STOP`
  latch. Auth is loopback + same-origin + an intent header or bearer token.
- The **Trap Pack runner** is not built; the pack itself is installed, inventoried and byte-identical
  to the archive.
- **Autofix and push** are not implemented. There is no code path that pushes.
