<div align="center">

# Documentation

**Every document in this repository: who it is for, what it answers, and what keeps it true.**

[← README](../README.md) · [RUBRIC](RUBRIC.md) · [ARCHITECTURE](ARCHITECTURE.md) · [OPERATIONS](OPERATIONS.md) · [JUDGE](JUDGE.md)

</div>

---

## Pick a path

```mermaid
flowchart LR
    START(["You have five minutes"]) --> J{"Judging?"}
    J -->|yes| R["RUBRIC.md<br/>each criterion + its proof"] --> JG["JUDGE.md<br/>make judge, then six proofs"] --> EV["evidence/<br/>raw output"]
    J -->|no| O{"Running it?"}
    O -->|yes| Q["README quickstart"] --> OP["OPERATIONS.md<br/>deploy · monitor · stop · recover"]
    O -->|no| A["ARCHITECTURE.md<br/>nine diagrams"] --> AG["AGENT.md"] --> SF["SAFETY.md"] --> EL["EVAL.md"]
```

## Every document

| Document | Answers | Kept true by |
|---|---|---|
| [`README.md`](../README.md) | What is it, how do I run it, what are its limits | `docs-check`: generated counts, every CLI command named, every analyzer rule named, the honest-limits section present; every command and flag checked against the CLI |
| [`RUBRIC.md`](RUBRIC.md) | Where each judging point is earned, with the command that proves it | generated counts; link and anchor check; every command checked against the CLI |
| [`JUDGE.md`](JUDGE.md) | How to check every claim yourself, in three paths | every command checked against the CLI; `make judge` is the first path |
| [`OPERATIONS.md`](OPERATIONS.md) | How to deploy, monitor, stop and recover it; every setting | `docs-check` fails if a setting in `config.py` is missing here; flags checked against the CLI |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | How the parts fit, in nine diagrams | link check; each section names the file that implements it |
| [`AGENT.md`](../AGENT.md) | Tools, permissions, models, the state machine | `docs-check`: module and line counts, structural claims |
| [`SAFETY.md`](../SAFETY.md) | Every guardrail and the line that enforces it | `docs-check` fails if a policy rule in the code is not documented here |
| [`EVAL.md`](../EVAL.md) | Measured results, with the commands | `docs-check`: every analyzer rule named; numbers come from `vigil eval` / `vigil score` |
| [`evidence/README.md`](../evidence/README.md) | What each `make judge` check proves, and its limit | regenerated from [`EVIDENCE.md`](EVIDENCE.md) by every `make judge`; `vigil demo check` fails if it names another commit |
| [`COMPARISON.md`](COMPARISON.md) | How this differs from the obvious approaches | a dated snapshot: the commit it was measured at is in its first line |
| [`DEMO.md`](../DEMO.md), [`demo/`](demo/SHOTLIST.md) | What to record, and how a take is checked | `vigil demo check` (the packet), `vigil demo verify-take` (the take against its sealed trace) |
| [`NEARMISS.md`](../NEARMISS.md) | What went wrong while building it, and what now prevents it | a dated log: entries are records, never rewritten |
| [`site/`](../site/README.md) | The project as a website | `check_site_claims.py` forbids sentences that stopped being true; Node re-verifies the trace chain the site shows |
| [`HANDOFF-TO-CLAUDE.md`](HANDOFF-TO-CLAUDE.md) | The engineering handoff of 28 Nov | a snapshot, kept unchanged as a record |

Every relative link and heading anchor in all of these is resolved by `make docs-check`, and so is every
figure below. A dead link fails the build.

## Figures

All figures are hand-written SVG: text you can diff, sharp at any size, readable on light and dark
backgrounds, each with a `<title>` and a description for screen readers.

| | |
|---|---|
| <img src="img/system.svg" alt="System overview" width="100%"><br>**System overview** · [`img/system.svg`](img/system.svg) | <img src="img/pipeline.svg" alt="The nine-phase pipeline" width="100%"><br>**The pipeline with exits** · [`img/pipeline.svg`](img/pipeline.svg) |
| <img src="img/dispatch.svg" alt="The seven dispatch gates" width="100%"><br>**The dispatch order** · [`img/dispatch.svg`](img/dispatch.svg) | <img src="img/kill.svg" alt="The kill switch and compensation" width="100%"><br>**Kill and withdraw** · [`img/kill.svg`](img/kill.svg) |
| <img src="img/trace.svg" alt="The hash-chained, sealed trace" width="100%"><br>**The trace is the receipt** · [`img/trace.svg`](img/trace.svg) | <img src="img/rubric.svg" alt="The rubric mapped to evidence" width="100%"><br>**The rubric, mapped to evidence** · [`img/rubric.svg`](img/rubric.svg) |

## Conventions these documents follow

- **Every number names the command that produced it.** Counts the code can compute sit between
  `<!--V:name-->` markers and are rewritten by `make docs-fix`; `make docs-check` fails if one is stale.
- **The three scoreboards are never mixed.** `vigil score --mode offline`, `vigil score --mode replay` and
  `vigil eval` measure different things, and each figure says which one it is.
- **A limit is written next to the claim it limits**, not in a footnote.
- **A corrected statement stays visible as corrected.** The site keeps "it used to …" sentences on
  purpose, and `check_site_claims.py` requires them.
- **Digests use the `vigil-canon/2` profile** everywhere they are mentioned.
