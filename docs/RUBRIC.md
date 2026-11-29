<div align="center">

# RUBRIC.md

**The judging criteria, one by one, with the command that proves each claim.**

[← README](../README.md) · [JUDGE](JUDGE.md) · [ARCHITECTURE](ARCHITECTURE.md) · [OPERATIONS](OPERATIONS.md) · [SAFETY](../SAFETY.md) · [EVAL](../EVAL.md) · [Docs index](README.md)

</div>

---

<p align="center"><img src="img/rubric.svg" alt="The five criteria as bars proportional to their weight (Autonomy 30, Usefulness 25, Reliability 20, Engineering 15, Demo 10), each with its strongest evidence, and the four safety bonus items below" width="100%"></p>

This page is for the person scoring the project. It does not argue that Vigil deserves the points. It
lists what Vigil does under each criterion, the command that shows it, and where the claim stops. Every
command runs from a fresh clone with **no API key, no Docker and no network** unless the row says
otherwise. The `pytest` lines use `-o addopts=""` so the files run exactly as named.

> [!TIP]
> **One command covers most of this page:** `make judge` runs nineteen checks in about 50 seconds and
> writes the raw output of each into [`evidence/`](../evidence/README.md). The rest of this page tells you
> which check, test or file answers each criterion.

## Contents

| | Criterion | Weight | One-line answer |
|---|---|---:|---|
| 1 | [Autonomy](#1-autonomy--30) | 30 | It runs unattended on real repositories, resumes after a crash, and needs nobody for a normal review |
| 2 | [Usefulness](#2-usefulness--25) | 25 | It finds the real defect, stays quiet on clean code, and every model finding is proven against the diff |
| 3 | [Reliability](#3-reliability--20) | 20 | Faults are retried, isolated, queued or reconciled, and chaos tests check that the run recovered |
| 4 | [Engineering](#4-engineering--15) | 15 | Layered, strictly typed, red/green tested, and its docs are checked against the code |
| 5 | [Demo](#5-demo--10) | 10 | One command gives a verdict, and a filmed take is checked against its own sealed trace |
| + | [Safety bonus](#safety-bonus--4) | +4 | Guardrails, live monitoring, a kill switch that withdraws, and a signed audit trail |

---

## 1. Autonomy · 30

**What it means here:** after it is set up, the agent reviews every new push on its own, decides what to
do from what it finds, and only involves a human when it should.

| Claim | Prove it | Where |
|---|---|---|
| Watches a **real** GitHub repository unattended, one review per `(repo, PR, head)` | `uv run vigil watch --help` · `uv run pytest tests/trigger/test_watch.py -q -o addopts=""` | [`trigger/`](../src/vigil/trigger), [`forge/github.py`](../src/vigil/forge/github.py) |
| GitHub can push to it: HMAC on the raw bytes, a repeated delivery is dropped, admission control in front | `uv run pytest tests/trigger/test_webhook.py -q -o addopts=""` | `vigil serve-webhook` |
| **Survives its own crash**: a durable run resumes from its newest checkpoint, in the same trace, without repeating a write | `uv run pytest tests/store/test_resume.py -q -o addopts=""` | `vigil resume`, `vigil runs` |
| The watcher resumes stale runs **before** taking new work | same file, plus `tests/store/test_durable_runs.py` | [`runs.py`](../src/vigil/runs.py) |
| Plans, gathers, analyses, verifies, acts and summarises with no prompt from a person | `uv run vigil run --repo fake:fx03 --pr 3 --mode offline` | [pipeline](ARCHITECTURE.md) |
| It **degrades instead of stopping**: with no model key or no sandbox it still posts a review and names what it skipped | the run above prints `degraded{capability:"llm"}` and says the tests were not run | [`phases/`](../src/vigil/phases) |
| It knows when to stop and **escalate** to a human: an unreadable PR, an oversized diff, an exhausted budget | `uv run pytest tests/unit/test_statemachine.py -q -o addopts=""` | [`statemachine.py`](../src/vigil/statemachine.py) |
| It reports progress on the pull request itself, as a live **commit status** naming the phase | `uv run pytest tests/forge/test_checkrun.py -q -o addopts=""` | [`forge/`](../src/vigil/forge) |

<details>
<summary><b>Limit</b></summary>

`make judge` runs on bundled fixtures, so it needs no token and no network. The real-GitHub path is
tested against an in-memory GitHub that uses GitHub's REST shapes, and was run against github.com in
shadow mode (`psf/requests#7502`). To watch it write, point it at a repository you own:
[Review a real pull request](../README.md#review-a-real-pull-request).
</details>

---

## 2. Usefulness · 25

**What it means here:** the review is worth reading. It finds real defects, doesn't invent them, and the
reader can check every line.

| Claim | Prove it | Result |
|---|---|---|
| Finds the labelled defects, deterministically | `uv run vigil score --mode offline` | recall **100% (10/10)**, precision **100% (10/10)** |
| With the recorded model answers too | `uv run vigil score --mode replay` | recall **100% (10/10)**, precision **91.7% (11/12)** |
| Stays quiet on clean code: **four clean controls**, where any finding counts as a false positive | `uv run vigil fixtures list` | 0 findings on every control |
| The labels are honest: every label names a real rule on a real added line | `uv run vigil fixtures verify` | exit 0 |
| A model finding is published only if the file is in the diff, the line exists on the side claimed, and the quoted evidence is in that line | `uv run pytest tests/verify/ -q -o addopts=""` | the [grounding gate](../SAFETY.md) |
| Eight deterministic analyzer rules run **first**, with no key and no network | `uv run pytest tests/analyzers/ -q -o addopts=""` | [rule table](../README.md#-what-it-can-do-today) |
| The review is one `COMMENT`, with inline comments capped per file and a "what was not checked" section | `uv run vigil run --repo fake:fx03 --pr 3 --mode replay --shadow` | the exact review, written nowhere |

Every rate on this page is printed with a **Wilson interval** by `vigil eval`, because ten defects is a
demonstration rather than a benchmark: `10/10` reads as `100% (10/10, 95% CI 72%-100%)`.

<details>
<summary><b>Limit</b></summary>

The scored corpus is fourteen fixtures: ten labelled defects and four clean controls. The one replay
false positive is a real issue the labels don't name (`is_admin` raising on a missing user). It counts
against precision anyway, because a corpus that scored it as correct would be marking its own homework.
</details>

---

## 3. Reliability · 20

**What it means here:** when a dependency fails, the run still ends in a known state, and nothing is lost,
repeated or hidden.

| Fault | Behaviour | Prove it |
|---|---|---|
| A transient model failure (429, 503) | Retried with deterministic backoff; `Retry-After` is a floor | `tests/reliability/test_retry.py` |
| The model provider is down | The **circuit breaker** opens, calls fail fast, and the run degrades to the analyzers and still posts | `tests/reliability/test_breaker.py`, `tests/reliability/test_chaos.py` |
| A permanent failure (404) | Not retried, so the cause stays visible | `tests/reliability/test_chaos.py` |
| The review POST fails | Composed review saved to a durable, fsynced **outbox**, retried with the same idempotency key | `tests/reliability/test_outbox.py` |
| A crash between a write and its record | The ledger marks it `pending`; resume **reconciles** it with the forge instead of repeating it | `tests/reliability/test_idem.py`, `tests/store/test_resume.py` |
| A kill during a backoff sleep | Stops at once; checked before every attempt and every sleep | `tests/reliability/test_chaos.py` |
| A torn trace line from a crash | Cut on reopen; the repair is recorded as `trace_repaired` | `tests/unit/test_trace.py` |
| A second process on the same run | A lease is held and renewed; a second runner is refused | `tests/unit/test_store.py`, `tests/store/test_resume.py` |
| The same input, twice | Byte-identical traces in `offline` and `replay` modes | `make judge` → `evidence/determinism/digests.txt` |

The chaos tests don't stop at "it did not crash". They assert that the findings are still there, the
review was still posted, the degradation was recorded, and nothing was pushed.

Run the whole block: `uv run pytest tests/reliability tests/store -q -o addopts=""`.

---

## 4. Engineering · 15

**What it means here:** the code is built to be changed safely by someone who didn't write it.

| Property | Evidence |
|---|---|
| **<!--V:modules-->105<!--/V:modules--> modules, <!--V:src_lines-->25,315<!--/V:src_lines--> lines**, six layers, imports point one way only | `tests/dx/test_layering.py` fails on an upward import |
| **<!--V:tests-->1285<!--/V:tests--> tests** in <!--V:test_files-->72<!--/V:test_files--> files, offline, in seconds | `make test` |
| Strict typing on the core | `make type` (`mypy --strict`) |
| Policy is a **table in code**, not a prompt: <!--V:policy_rules-->16<!--/V:policy_rules--> rules, first match wins, default DENY | `uv run vigil policy show` |
| Every tool argument is validated strictly (`extra="forbid"`) before policy sees it | [`tools/schemas.py`](../src/vigil/tools/schemas.py) |
| Red/green discipline: a fix ships with a test that **fails on the old code** | [`NEARMISS.md`](../NEARMISS.md) records each one |
| No dead configuration: a test recomputes the settings nothing reads, and fails unless that set is empty | `tests/unit/test_settings_are_consumed.py` |
| The docs can't drift: counts, commands, rule ids and every setting in [OPERATIONS](OPERATIONS.md) are checked against the code | `make docs-check` |
| The website can't drift: stale sentences are forbidden, and corrected ones are required | `make claims-check` |
| Secrets: `.env` is in no commit, and a custom rule catches the key format this project uses | `gitleaks git . -c .gitleaks.toml --log-opts="--all"` |
| CI reruns all of it from a clean checkout on every push | [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) |

`make gate` is the same set CI runs: lint, types, tests, fixtures, docs and claims.

---

## 5. Demo · 10

**What it means here:** a judge can see it work, and can check that what they saw was real.

| | Where |
|---|---|
| **One command, one verdict**: nineteen checks, raw evidence, exit 0 only if all pass | `make judge` → [`evidence/`](../evidence/README.md) |
| The project as a website, with the trace's hash chain recomputed **in your browser** and a Tamper button | <https://pal-123456789.github.io/vigil/> |
| A filmed take is checked against the **sealed trace of the run that was filmed**: required events present, chain intact | `uv run vigil demo verify-take <trace> --beat hero` |
| The submission packet checks itself, including whether the evidence names this commit | `uv run vigil demo check` |
| Shot list, takes and captions for the video | [`DEMO.md`](../DEMO.md), [`demo/`](demo/SHOTLIST.md) |
| Three ways to check it yourself, from 50 seconds to a live run | [`JUDGE.md`](JUDGE.md) |

---

## Safety bonus · +4

<p align="center"><img src="img/kill.svg" alt="The four kill channels converge on one cancel token; the outcome table shows what Vigil withdraws depending on when the kill lands" width="100%"></p>

### Guardrails · +1

<!--V:policy_rules-->16<!--/V:policy_rules--> policy rules, evaluated in order by [`policy/engine.py`](../src/vigil/policy/engine.py). Anything no rule allows is
**denied**. It can't merge, approve, push, delete a branch or run a shell: there is no code path for any
of them, and the policy refuses them by name anyway. A write the model proposes is denied (`R-LLM`). A
call outside its phase, its target or its plan is denied (`R-PHASE`, `R-TARGET`, `R-PLAN`). A review is
`COMMENT` or nothing (`R-REVIEW-EVENT`).

```bash
uv run vigil policy show
uv run pytest tests/policy -q -o addopts=""
```

### Live Monitoring · +1

`vigil monitor` serves Mission Control on loopback. It shows live phases, tool calls, policy decisions
and cost over SSE, with per-run badges (mode, review state, sealed, key kind). It has a **Verify chain**
button and the kill buttons. Kill routes need an intent header and refuse cross-origin requests;
`make judge` checks all three answers (403, 403, 200).

```bash
uv run vigil monitor                       # http://127.0.0.1:8700
uv run pytest tests/monitor -q -o addopts=""
```

### Kill Switch · +1

Four channels feed one cancel token: `vigil kill`, the dashboard, the `~/.vigil/STOP` latch, and a
per-run kill file polled every 200 ms. The token is checked last before every handler, before every retry
and before every sleep. Then the run **takes back what it staged**: the pending review is withdrawn through
the policy-checked `discard_review` tool (`R-DISCARD`). That holds even when the kill lands mid-request,
by finding the run's own hidden marker. The run ends `aborted`, never `done`.

```bash
uv run pytest tests/reliability/test_kill_withdraws_review.py tests/reliability/test_compensation_paths.py -q -o addopts=""
make judge                                 # evidence/kill/latch.txt
```

### Audit Trail · +1

Every event is redacted, canonicalised (`vigil-canon/2`) and hash-chained to the one before. The run ends
in a seal: head hash, event count and an **Ed25519 signature**. With an operator key the public half is
declared inside the chain, so `--require-signature` proves who wrote it, not only that nobody changed it.
Edit one byte and verification names the line.

```bash
uv run vigil audit verify evidence/audit/signed/run.jsonl \
  --pubkey "$(cat evidence/audit/signed/public_key.txt)" --require-signature
```

---

<div align="center">

**Found a claim on this page that a command does not back up?** That is a bug. The [honest limits](../README.md#honest-limits)
list what is deliberately out of scope.

</div>
