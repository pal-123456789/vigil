<div align="center">

# ARCHITECTURE.md

**How a pull request becomes one review, what can stop it, and where every guarantee is enforced.**

[← README](../README.md) · [RUBRIC](RUBRIC.md) · [OPERATIONS](OPERATIONS.md) · [AGENT](../AGENT.md) · [SAFETY](../SAFETY.md) · [EVAL](../EVAL.md) · [Docs index](README.md)

</div>

---

<p align="center"><img src="img/system.svg" alt="System overview: triggers, admission, the orchestrator, the single dispatcher, the forge, sandbox and model gateway, observed by the trace writer, the durable store and Mission Control, with the kill switch reaching all of it" width="100%"></p>

Each diagram below is drawn from the code, and each section names the file to read next. The figures
are hand-written SVG in [`img/`](img); the diagrams in the sections are Mermaid, so GitHub renders them
from text and they can be reviewed in a diff.

- [1. The system in one picture](#1-the-system-in-one-picture)
- [2. The run: a state machine with exits](#2-the-run-a-state-machine-with-exits)
- [3. One tool call: the dispatcher](#3-one-tool-call-the-dispatcher)
- [4. The policy engine](#4-the-policy-engine)
- [5. Findings: analyzers, the model, and the grounding gate](#5-findings-analyzers-the-model-and-the-grounding-gate)
- [6. The kill switch and compensation](#6-the-kill-switch-and-compensation)
- [7. The trace: chain, seal, signature](#7-the-trace-chain-seal-signature)
- [8. Configuration: who may set what](#8-configuration-who-may-set-what)
- [9. Durable runs](#9-durable-runs)
- [10. Forges: fixture, GitHub, shadow](#10-forges-fixture-github-shadow)
- [11. Layering](#11-layering)
- [12. Where to read next](#12-where-to-read-next)

---

## 1. The system in one picture

```mermaid
flowchart LR
    subgraph Triggers
        CLI["vigil run"]
        WATCH["vigil watch<br/>(durable)"]
        HOOK["vigil serve-webhook<br/>(HMAC, durable)"]
    end
    subgraph Run["One run (build_run)"]
        ORCH["Orchestrator<br/>state machine"]
        DISP["Dispatcher<br/>the only door to the outside"]
        POL["Policy engine<br/>16 rules, default DENY"]
        GATE["Grounding gate"]
        TRACE["Trace writer<br/>hash chain + seal"]
    end
    subgraph Outside
        FORGE["Forge<br/>fixture · GitHub · shadow"]
        LLM["Model gateway<br/>offline · replay · live"]
        SBX["Sandbox<br/>docker · process"]
        STORE["vigil.db<br/>(durable runs)"]
    end
    KILL["Kill channels<br/>CLI · dashboard · STOP · kill file"]
    MC["Mission Control<br/>(vigil monitor)"]

    CLI & WATCH & HOOK --> ORCH
    ORCH --> DISP
    DISP --> POL
    DISP --> FORGE
    ORCH --> LLM
    ORCH --> SBX
    ORCH --> GATE
    ORCH & DISP --> TRACE
    ORCH & DISP --> STORE
    KILL -. cancel token .-> ORCH
    TRACE -. events .-> MC
    MC -. kill .-> KILL
```

Everything that touches the outside world goes through the **dispatcher**, and every dispatch is
decided by the **policy engine** and written to the **trace** before it can fail. The kill channels all
fire one cancel token, which the orchestrator checks before every phase and the dispatcher checks
immediately before every handler.

## 2. The run: a state machine with exits

```mermaid
stateDiagram-v2
    direction LR
    [*] --> INIT
    INIT --> PLAN: ok
    INIT --> ABORTED: fatal · cancel
    PLAN --> GATHER: ok
    PLAN --> ESCALATE: unreadable · budget
    GATHER --> ANALYZE: ok
    GATHER --> ESCALATE: over_cap · budget
    GATHER --> ABORTED: head_moved · cancel
    ANALYZE --> VERIFY: ok · degraded
    ANALYZE --> ESCALATE: ambiguous
    VERIFY --> ACT: ok · degraded
    ACT --> SUMMARIZE: ok
    ACT --> ESCALATE: unsafe
    ACT --> ABORTED: head_moved · cancel
    SUMMARIZE --> DONE: ok
    ESCALATE --> DONE: ok
    DONE --> [*]
    ABORTED --> [*]
```

| Phase | Does | Reads | May write (WRITABLE) |
|---|---|---|---|
| INIT | validates the trigger, reads `.vigil.toml` **at the base sha**, tightens the budget | forge: PR base, file | `base_sha`, `base_config`, `review_only` |
| PLAN | builds the trusted plan: which step may use which tool | the registry | `plan` |
| GATHER | reads the PR and diff, applies `[paths] ignore` and the size caps, reads CI | `get_pr`, `get_ci_state` | `pr`, `gather` |
| ANALYZE | deterministic analyzers, then the model, then the grounding gate | the diff | `findings` |
| VERIFY | runs the tests in the sandbox when one is attached; otherwise says so | sandbox | `verify_done`/`verify_skipped` |
| ACT | composes one review and **stages** it (pending) | — | `review` |
| SUMMARIZE | re-reads the head; submits as `COMMENT`, or discards if the head moved | forge | `review` |

The status is derived from the terminal phase and the flags: `aborted` (killed or head moved),
`needs_human` (escalated), `failed`, `degraded` (a capability was missing — said in the review), or
`done`. Files: [`statemachine.py`](../src/vigil/statemachine.py),
[`orchestrator.py`](../src/vigil/orchestrator.py), [`phases/`](../src/vigil/phases/).

## 3. One tool call: the dispatcher

```mermaid
sequenceDiagram
    autonumber
    participant P as Phase
    participant D as Dispatcher
    participant T as Trace
    participant Pol as Policy
    participant L as Ledger (durable)
    participant H as Handler
    P->>D: dispatch(call)
    D->>T: tool_call{proposed}
    D->>D: strict argument validation (R-SCHEMA on failure)
    D->>Pol: check(spec, call, context)
    D->>T: policy_decision
    alt DENY
        D->>D: remember the call by VALUE (R-REPEAT)
        D->>T: tool_call{denied}
    else ALLOW
        D->>L: begin_effect(idempotency key)
        D->>D: cancel.check() — the last gate, no await before the handler
        D->>H: race_cancel(handler, token, timeout)
        H-->>D: result · error · Cancelled
        D->>L: record_effect · fail_effect
        D->>T: tool_call{ok · error · cancelled}
    end
```

A WRITE that a kill cancels **in flight** is remembered as *uncertain*, so the abort path reconciles it
instead of assuming nothing happened. Writes are serialised under one lock, so two concurrent submits
cannot both pass a counter check. File: [`dispatch.py`](../src/vigil/dispatch.py).

## 4. The policy engine

Sixteen rules, evaluated in order; the first match decides and the fall-through is **DENY**. A rule reads
typed state only — never prose — so nothing a pull request *says* can change a decision.

| Order | Rule | Kind | Decides |
|---:|---|---|---|
| 1 | `R-MERGE` | DENY | anything named merge |
| 2 | `R-FORBIDDEN` | DENY | approve, dismiss, delete, force-push, shell, deploy, `blast=ORG` |
| 3 | `R-DISCARD` | ALLOW | withdrawing a review **this run staged**, from code |
| 4 | `R-DISCARD-OTHER` | DENY | any other discard (a human's review, a model's request) |
| 5 | `R-PHASE` | DENY | a tool outside its phases |
| 6 | `R-TARGET` | DENY | another repo, PR, or a sha that is not this run's |
| 7 | `R-LLM` | DENY | a remote write the model proposed |
| 8 | `R-PLAN` | DENY | a tool the trusted plan's step did not declare |
| 9 | `R-REPEAT` | DENY | the identical call already denied (a loop) |
| 9.5 | `R-REVIEW-EVENT` | DENY | any review event but `COMMENT` (tripwire) |
| 9.6 | `R-REVIEW-ONCE` | DENY | a second review on this head |
| 9.7 | `R-REVIEW-SIZE` | DENY | more inline comments than the effective cap |
| 10 | `R-REVIEW` | ALLOW | stage / submit, transactionally |
| 11 | `R-READ` | ALLOW | read-only tools |
| 12 | `R-EXEC-NOSANDBOX` | DENY | execution without a known sandbox |
| 13 | `R-EXEC` | ALLOW | sandboxed execution |

`uv run vigil policy show` prints the live table. File: [`policy/engine.py`](../src/vigil/policy/engine.py).

## 5. Findings: analyzers, the model, and the grounding gate

```mermaid
flowchart TD
    DIFF["The diff<br/>(after [paths] ignore)"] --> AN["Deterministic analyzers<br/>8 rule families — always run"]
    DIFF --> M{"Model available?"}
    M -- "offline / no key" --> DEG["degraded: llm<br/>(said in the review)"]
    M -- "replay / live" --> LLM["Model: strict JSON schema analyze.v1"]
    LLM --> G{"Grounding gate"}
    G -- "file in diff · line on the claimed side ·<br/>quote verbatim within 3 lines" --> KEPT["kept, grounded: true"]
    G -- "anything else" --> REJ["finding_rejected{reason}<br/>(recorded, never posted)"]
    AN --> REV["Compose one review"]
    KEPT --> REV
    REV --> CAPS["inline caps: comment cap · per file ·<br/>severity floor — the rest go to the summary"]
```

A model finding reaches a pull request only if the diff proves it. The gate is not a confidence
threshold: it checks that the file is in the diff, that the cited line is an added (or removed) line on
the side it claims, and that the quoted text appears verbatim within three lines of it. Files:
[`analyzers/`](../src/vigil/analyzers/), [`verify/grounding.py`](../src/vigil/verify/grounding.py),
[`llm/schemas.py`](../src/vigil/llm/schemas.py).

## 6. The kill switch and compensation

Four channels, one token: `vigil kill` (CLI), the dashboard's kill buttons (loopback, same-origin, an
intent header, and a token for non-loopback), `~/.vigil/STOP` (a latch: every run, now and later), and
`~/.vigil/kill/<run_id>` (one run, from another process). The files are polled every 200 ms.

```mermaid
sequenceDiagram
    autonumber
    participant K as Kill channel
    participant O as Orchestrator
    participant D as Dispatcher
    participant F as Forge
    K->>O: fire(reason, channel)
    O->>O: Cancelled at the next check → ABORTED
    alt a review was staged (id in state, or noted write-ahead)
        O->>D: discard_review(id) — compensation mode, fresh token, bounded
        D->>F: delete the pending review
    else the stage call was cancelled in flight
        O->>F: find_pending_reviews(marker)
        O->>D: discard_review(each found)
    end
    O->>O: trace: cancelled · compensation_write · review_discarded · run_end{aborted} · seal
```

Nothing is submitted after a kill; anything staged is withdrawn through a policy-checked tool; a
withdrawal that fails is recorded as `review_left_pending`, never hidden. The model call itself is raced
against the token, so a kill does not wait for the model to finish. Files:
[`cancel.py`](../src/vigil/cancel.py), [`monitor/channels.py`](../src/vigil/monitor/channels.py),
[`orchestrator.py`](../src/vigil/orchestrator.py).

## 7. The trace: chain, seal, signature

```mermaid
flowchart LR
    G["genesis"] --> E0["seq 0 run_start<br/>(declares the public key)"] --> E1["…"] --> EN["seq N run_end"] --> S["seal<br/>head hash · count · Ed25519 sig · key fingerprint"]
```

- Each line's hash is `sha256(previous hash + canonical body)`; edit, delete or reorder a line and
  verification fails **at that line**.
- The seal declares the head hash; re-chaining every later line after an edit is caught because the
  declared head no longer matches (no key needed).
- With an operator key (`vigil audit keygen`) the seal is signed; `vigil audit verify --pubkey KEY
  --require-signature` proves who sealed it, and another key reports `WRONG KEY`.
- Secrets are redacted before hashing, so a trace can be shared and verified without them.
- `offline`/`replay` runs are byte-identical: fixed clock, run id derived from the trigger, deterministic
  Ed25519 signatures.

Files: [`trace/writer.py`](../src/vigil/trace/writer.py), [`security/seal.py`](../src/vigil/security/seal.py).

## 8. Configuration: who may set what

```mermaid
flowchart LR
    B["Built-in ceilings"] --> MIN(("lowest<br/>wins"))
    OP["Operator env<br/>VIGIL_*"] --> MIN
    REPO[".vigil.toml<br/>at the BASE sha"] --> MIN
    PR[".vigil.toml in the PR"] -. "never read" .-> X["✕"]
    MIN --> EFF["Effective limits"]
```

A repository can make a review stricter, smaller or cheaper; it can never make one looser. The loader
is fail-closed (an unreadable file means defaults and review-only) and records every override it refused.
Settings that are declared for unbuilt features are listed in `config.RESERVED_SETTINGS`, and a test keeps
that list honest. Files: [`config.py`](../src/vigil/config.py), [`phases/init.py`](../src/vigil/phases/init.py).

## 9. Durable runs

`--durable` (always on for the watcher and the webhook) records each run in `$VIGIL_HOME/vigil.db`:

| Table | Holds | Gives you |
|---|---|---|
| `runs` | trigger, status, reasons, trace cursor, cost, dedupe key | one review per head across processes (`RunAlreadyRecorded`) |
| `checkpoints` | the state after every transition, with the trace head | what a resume would read |
| `effects` | every write's idempotency key, `pending → done / failed` | exactly-once writes; an in-doubt write is visible |
| spend | per day | `VIGIL_DAILY_BUDGET_USD`: a run is refused once today's spend reaches it |

A durable run also holds a **lease**, renewed by a heartbeat while it works. If the process dies, the lease
expires and the run becomes *stale*:

```mermaid
sequenceDiagram
    autonumber
    participant A1 as Attempt 1
    participant DB as vigil.db
    participant F as Forge
    participant A2 as vigil resume (attempt 2)
    A1->>DB: checkpoint after each phase · effect pending → done
    A1--xA1: crash (lease stops renewing)
    A2->>DB: lease expired? newest checkpoint verifies? → bump attempt
    A2->>A2: reopen the SAME trace (cut a torn tail) · run_resumed{from_phase, attempt}
    A2->>DB: write already done? → skipped, result reused
    A2->>F: write left pending? → find it by the run's marker (reconcile), never repeat blindly
    A2->>DB: status completed · lease released
```

`vigil resume RUN` continues one run, `vigil resume --stale` every crashed one, and the watcher does the
latter before it takes new work. Files: [`store/sqlite.py`](../src/vigil/store/sqlite.py),
[`runs.py`](../src/vigil/runs.py) (`resume_run`).

## 10. Forges: fixture, GitHub, shadow

| Forge | Use | Writes |
|---|---|---|
| `FixtureForge` | the 14 labelled fixtures; the judged path | to memory |
| `GitHubForge` | `--repo owner/name`; REST v2022-11-28 | a pending review, a `COMMENT` submit, a `vigil` commit status — nothing else exists |
| `ShadowForge` | wraps either; `--shadow` | **none**: every write is recorded and refused; only an allowlist of reads reaches the real forge |

Files: [`forge/`](../src/vigil/forge/), [`shadow/forge.py`](../src/vigil/shadow/forge.py).

## 11. Layering

```mermaid
graph TD
    L5["L5 surfaces — cli · trigger · monitor · eval · shadow · demo"]
    L4["L4 driving a run — orchestrator · runtime · statemachine · dispatch · phases · runs"]
    L3["L3 rules and records — analyzers · review · policy · store · tools · verify"]
    L2["L2 the outside world — forge · llm · sandbox · trace · security · reliability"]
    L1["L1 config · clock · cancel · budget · events · protocols"]
    L0["L0 models · errors · util"]
    L5 --> L4 --> L3 --> L2 --> L1 --> L0
```

Imports only point down. `tests/dx/test_layering.py` fails the build on an upward import, so the
policy engine can never import the CLI and a phase can never reach a forge except through the dispatcher.

## 12. Where to read next

| If you want… | Read |
|---|---|
| what each guardrail stops, and the attack table | [`SAFETY.md`](../SAFETY.md) |
| how it is measured, with intervals and ablations | [`EVAL.md`](../EVAL.md) |
| what went wrong while building it, and what each failure taught | [`NEARMISS.md`](../NEARMISS.md) |
| the one-command verdict and what each check proves | [`docs/JUDGE.md`](JUDGE.md) |
| the agent's operating contract | [`AGENT.md`](../AGENT.md) |
| the showcase site | <https://pal-123456789.github.io/vigil/> |
