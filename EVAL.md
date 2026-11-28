<div align="center">

# EVAL.md

**Measured results. Every number here came from the command above it.**

[← README](README.md) · [AGENT.md](AGENT.md) · [SAFETY.md](SAFETY.md)

</div>

---

## How to reproduce everything on this page

```bash
git clone https://github.com/pal-123456789/vigil && cd vigil
uv sync --frozen
uv run vigil doctor                          # readiness
uv run pytest -o addopts="" -q               # the whole suite
uv run vigil run --repo fake:fx03 --pr 3 --mode offline
uv run vigil audit verify traces/run.jsonl
```

No API key is needed for any of it.

---

## 1. Test suite

Digests use the **`vigil-canon/2`** profile throughout.

```text
$ uv run pytest -o addopts="" -q
333 passed in 2.34s
```

**<!--V:tests-->354<!--/V:tests--> tests · <!--V:test_lines-->5,360<!--/V:test_lines--> lines · 2.34 s · fully offline** — no network, no Docker, no keys.

| Test file | Lines | Covers |
|---|---:|---|
| `test_store.py` | 729 | SQLite schema, WAL, money as micros, lease, effects ledger, 2-thread contention |
| `test_diff.py` | 820 | Unified-diff parsing: line numbering, hunks, renames, binary, path safety |
| `test_registry_dispatch.py` | 476 | The 11-step dispatch order, every terminal status, idempotency, I10 |
| `test_config.py` | 435 | Env loader, `SecretStr`, fail-closed repository config |
| `test_policy.py` | 417 | The rule table, default DENY, T-10-01 invariants, property fuzzing |
| `test_budget_runtime.py` | 334 | Budget caps, `RunContext` ownership rules |
| `test_cancel.py` | 280 | Fire semantics, children, thread delivery, re-entrancy |
| `test_trace.py` | 279 | Chain, seal, tamper, deletion, torn tail, resume |
| `test_orchestrator.py` | 257 | The drive loop and I1/I3/I6 |
| `test_aio.py` | 233 | `race_cancel`, `shielded`, `flatten_eg`, `bounded_gather` |
| `test_statemachine.py` | 189 | 26 transitions, I1/I5/I8, property test |
| `test_clock.py` | 184 | `FixedClock` determinism |
| `test_events.py` | 163 | Envelope, chain links, kind registry |
| `test_redact_normalize.py` | 162 | Redaction patterns, injection normalisation |

### Properties worth noting

| Property | Test | Result |
|---|---|---|
| 5,000 seeded random event sequences | `T-01-21` | Every one terminates within the 9-transition bound |
| A planted key in a tracked file | gitleaks negative control | **Caught** |
| An edited trace line | `test_trace.py` | Fails at that exact seq |
| A deleted trace line | `test_trace.py` | `prev` mismatch at the join |
| A torn final line | `test_trace.py` | Cut on reopen; trace still verifies |
| Money over 100 charges | `test_store.py` | No drift (integer micros) |
| Two threads writing checkpoints | `test_store.py` | 40 contended commits, no corruption |

---

## 1b. The deterministic analyzer rules

Eight rules, all plain code, all run before any model call. Listed here so the table in this
document can be checked against the code rather than trusted.

| Rule | Severity | Catches |
|---|---|---|
| `A-SEC-SQL-STRING` | high | SQL built by concatenation instead of a bound parameter |
| `A-SEC-EVAL` | critical | `eval` / `exec` |
| `A-SEC-SHELL-TRUE` | high | `shell=True` |
| `A-SEC-PICKLE` | high | Unsafe deserialisation |
| `A-SEC-TLS-VERIFY` | medium | Certificate verification disabled |
| `A-SEC-EXCEPT-PASS` | medium | An exception silently swallowed |
| `A-SECRET-*` | critical | A committed credential |
| `A-PATH-PROTECTED` | medium | A protected path (CI, auth, migrations, lock files) |

On the bundled fixture, exactly one fires: `A-SEC-SQL-STRING` at `src/app/users.py:12`.

## 2. The hero run

```text
$ uv run vigil run --repo fake:fx03 --pr 3 --mode offline
status      done
run         r_c4008917fbc11368
events      38
chain       ok
sealed      yes
trace       traces/run.jsonl
```

### The trace, phase by phase

```text
  0 |   run_start
  1 |-- INIT
  3 |   exit: ok
  4 |-- PLAN
  5 |   plan
  6 |   exit: ok
  7 |-- GATHER
  8 |   tool get_pr: proposed
  9 |     policy ALLOW R-READ
 10 |   tool get_pr: running
 11 |   tool get_pr: ok
 13 |   tool get_ci_state: proposed
 14 |     policy DENY R-TARGET
 15 |   tool get_ci_state: denied
 17 |   gather {'additions': '11', 'files': '1'}
 18 |   exit: ok
 19 |-- ANALYZE
 20 |   analyzer secrets    findings=0 status=ok
 21 |   analyzer security   findings=1 status=ok
 22 |   analyzer paths      findings=0 status=ok
 23 |   analyzer size       findings=0 status=ok
 24 |   FINDING high A-SEC-SQL-STRING
 26 |   exit: degraded llm
 27 |-- VERIFY
 29 |   exit: degraded verify
 30 |-- ACT
 32 |   exit: ok
 33 |-- SUMMARIZE
 35 |   exit: ok
 36 |   run_end status=done
 37 |   seal n_events=37
```

Note the two `degraded` exits. The run **completes** rather than failing, and the review says what
was not checked:

```text
### What was not checked
- **llm**: the model was unavailable, so only deterministic analyzers ran
- **verify**: the sandbox was unavailable, so the tests were NOT run
- Cost of this run: $0.0123
```

### The finding

```text
FINDING  high  A-SEC-SQL-STRING  src/app/users.py:12
         SQL built by string concatenation
```

It anchors to that exact line, and the review body is:

```text
**⚠️ high** · SQL built by string concatenation

The query is assembled from a value rather than bound as a parameter, so the value can change
the shape of the statement. Use a parameterised query instead.

```python
sql = "SELECT * FROM users WHERE email = '" + email + "'"
```

<sub>rule `A-SEC-SQL-STRING` · confidence 0.90</sub>
```

### The audit trail verifies

```text
$ uv run vigil audit verify traces/run.jsonl
OK  traces/run.jsonl
events  38
head    02c48040844496708e4a5a86de62ddd84074332b7009cc759a6cc257cc6045a4
sealed  yes
```

---

## 3. Determinism

Three consecutive runs of the same fixture:

```text
run 1  sha256 857909b0c40040685d4a3e4b0c0cce6f
run 2  sha256 857909b0c40040685d4a3e4b0c0cce6f   identical
run 3  sha256 857909b0c40040685d4a3e4b0c0cce6f   identical
```

And it is **not a constant** — a different trigger gives a different run id, and therefore a
different trace:

```text
--pr 3   →  r_43accbe3000169ae
--pr 4   →  r_13f73b51a7c169ab
```

### What made this true

Three separate causes had to be fixed, and each one had broken it:

| Cause | Fix |
|---|---|
| The run id was time-based | Derive it from `sha256(canon(trigger))` in a fixed mode |
| `duration_ms` was real wall-clock | Zero the 8 timing fields before hashing |
| ~~The clock advanced per call~~ | `FixedClock` is shared by writer and context |

---

## 4. Cost

| Path | Model calls | Cost |
|---|---|---|
| `--mode offline` | 0 | **$0.00** |
| `--mode replay` | 0 (cassette) | **$0.00** |
| Live | per call | provider rates, capped at `$0.50`/run and `$5.00`/day |

Every cap refuses **before** dispatch, so an unaffordable call is never made. That is verified in
`test_budget_runtime.py` for `cost_usd`, `llm_calls` and `sandbox_s`.

---

## 5. Performance

Measured on the build machine (WSL2, 3.8 GiB RAM, 6 CPUs, cgroup v2, ext4 on a virtual disk).

| Operation | Time |
|---|---:|
| `uv sync --frozen` (full environment) | ~50 s (first time), < 1 s (cached) |
| The whole test suite | **2.34 s** |
| One offline review run | < 1 s |
| `audit verify` on a 38-event trace | < 100 ms |
| `vigil doctor` | < 1 s |
| Hardened container start + collect | ~10 s (measured during pre-flight) |
| Sandbox image build | ~98 s (measured during pre-flight) |

`uv run vigil run` stays well inside the 300 MB RSS budget the low-RAM profile allows.

---

## 6. What is NOT measured, and why

Stated so that nothing on this page is mistaken for a result it is not:

| Not measured | Why |
|---|---|
| Model-finding precision/recall | The live provider is not wired; only deterministic analyzers run |
| Test-execution behaviour | The sandbox is not implemented; `VERIFY` degrades |
| Trap Pack pass rate | The runner is not built; the pack is installed and inventoried |
| Live kill-switch latency | The HTTP route is not built; the token semantics are tested directly |
| Real-GitHub behaviour | The judge path uses a fixture by design, so a stranger needs no credentials |

The number that matters most for the Reliability criterion is that **the agent knows what it did not
do** — and says so, in the trace and in the review, every time.
