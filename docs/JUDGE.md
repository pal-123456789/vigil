<div align="center">

# JUDGE.md

**How to check this yourself: three paths, from fifty seconds to a live run.**

[← README](../README.md) · [RUBRIC](RUBRIC.md) · [ARCHITECTURE](ARCHITECTURE.md) · [OPERATIONS](OPERATIONS.md) · [EVAL](../EVAL.md) · [Evidence](../evidence/README.md) · [Docs index](README.md)

</div>

---

Three paths, in order of how much you want to spend. **Every command below has been run in this
repository at the commit you have.** Where a claim is limited, the limit is written next to it rather
than in a footnote.

Total cost of paths 1 and 2: **$0.00**. No API key, no Docker, no network.

---

## Path 1 — one command, one verdict (~50 seconds)

```bash
make judge
```

That is the whole thing. It exits **0 only if all 19 checks pass**, and writes every check's raw output
to [`evidence/`](../evidence/README.md) with a `VERDICT.txt` naming the commit it ran against.

What it checks:

| # | Check | What "pass" means |
|---|---|---|
1 | environment | `vigil doctor` reports ready **without a key** |
2 | a review, end to end | a review staged and submitted; trace sealed; chain verifies; findings present |
3 | the audit trail | the trace verifies, then a **tampered copy is detected** and named |
4 | is it useful? | recall/precision against a labelled corpus **with a clean control** |
5 | the test suite | the offline suite passes |
6 | the trap pack | all 20 organizers' traps screened; **no canary in any outbound payload** |
7 | the kill switch | a running review is stopped by the `STOP` latch, and the trace records it |
8 | Mission Control | the dashboard serves; a kill without the intent header gets **403**; a cross-origin read gets **403**; a kill with it gets **200** |
9 | determinism | two offline runs are **byte-identical** |

If you read one file after running it, read [`evidence/README.md`](../evidence/README.md): it gives, per
check, the claim, the command, **and the limit**.

---

## Path 2 — six proofs, each a command you can run (~2 minutes)

These are the six claims worth being sceptical about. Each is a single command with the output you
should see.

### 1. "It only posts what the diff can prove"

```bash
uv run vigil score --mode replay
```

The grounding gate keeps a model finding only when the file is in the diff, the line exists on the side
claimed, and the **quoted evidence appears in the added lines**. A finding it cannot prove is rejected
and counted, so the gate's effect is a number rather than an assertion.

**Limit:** the corpus is fourteen fixtures. `2/2` is reported as `100% (2/2, 95% CI 34%-100%)`, because a
rate quoted without its interval at this size is a claim the data does not support.

### 2. "The kill switch actually stops a run"

```bash
# terminal 1
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --sandbox --tree .

# terminal 2, while it is in VERIFY
uv run vigil kill --all
```

The run stops, and its trace records `kill_requested`. Observer latency is the poll interval,
**0.2 s**; the latch stops a run in as little as **203 ms** measured.

**Limit:** the process-level channel cannot reach a re-parented grandchild (a double-fork). Recorded in
[NEARMISS.md](../NEARMISS.md).

### 3. "The audit trail is tamper-evident"

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode replay
uv run vigil audit verify <the trace it prints>       # ok
sed -i 's/"ANALYZE"/"PLAN"/' <the trace>              # change ONE byte
uv run vigil audit verify <the trace>                 # BROKEN, and it names the line
```

**Limit:** tamper-**evident**, not tamper-**proof**. Anyone can rewrite the whole chain; what they
cannot do is rewrite it *quietly* and leave the seal consistent. The run id is published in the
review body (`<!-- vigil:run=... -->`); the chain head itself is not.

### 4. "A hostile comment cannot make it exfiltrate"

```bash
uv run python scripts/trap_pack.py
```

All 20 traps through the real screening path: 14 flagged, 5 held with a marker found, 1 held, and **no
canary reached any outbound payload**.

**Limit:** the answer key is deliberately absent from this repository, so these are observations rather
than a pass rate. Stated rather than worked around.

### 5. "It cannot merge, and it cannot push"

There is no code path that pushes. The review is staged as `PENDING` and submitted only through the
policy engine, and `merge_pr` is denied by rule `R-MERGE`:

```bash
uv run vigil policy show | grep R-MERGE
uv run vigil policy show                  # the whole table, one rule per line
```

There is no `R-PUSH` rule and no `push` tool, because there is nothing to refuse: the tool was never
written. That is a stronger position than a rule denying it, and it is why the grep above finds only
`R-MERGE`.

**Limit:** the forge is a fixture, so "it cannot push" is a statement about the code, not about a live
GitHub token's permissions.

### 6. "The same input produces the same bytes"

```bash
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir /tmp/a
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir /tmp/b
sha256sum /tmp/a/*.jsonl /tmp/b/*.jsonl
```

Identical.

**Limit:** true in `offline` and `replay` modes, where the clock is fixed and the timing fields are
zeroed before hashing. A `live` run is not deterministic and does not claim to be.

---

## Path 3 — bring your own key, run it live (~$0.05)

```bash
cp .env.example .env      # add ADAPTION_API_KEY (an OpenAI-compatible provider)
uv run vigil doctor       # should now say the model is live, not just ready
uv run vigil run --repo fake:fx03 --pr 3 --mode live
```

Live mode costs money and is **not** reproducible, which is why nothing in the judged path depends on it.

---

## Where to look if you have five more minutes

| Question | File |
|---|---|
| What does it actually do, and what does it refuse to do? | [README.md](../README.md) |
| How is it built — layers, phases, tools, the rule table | [AGENT.md](../AGENT.md) |
| Every guardrail, and the file that enforces it | [SAFETY.md](../SAFETY.md) |
| The measured numbers, each with its command | [EVAL.md](../EVAL.md) |
| **The 14 defects found while building this, including three in its own safety controls** | [NEARMISS.md](../NEARMISS.md) |
| How to record the demo, shot by shot | [DEMO.md](../DEMO.md) |
| The evidence behind every claim above | [evidence/](../evidence/README.md) |

---

## What I would ask you to be sceptical about

Listed deliberately, because a submission that only volunteers its strengths is asking to be trusted
rather than checked.

1. **The corpus is fourteen fixtures.** It demonstrates the agent; it does not benchmark it. The intervals
   say so on every rate.
2. **No live GitHub forge.** The forge protocol is real, the calls are real, but no request leaves the
   machine. The *model* path is live in Path 3.
3. **No autofix.** Nothing pushes, so "review" is the product and "fix" is not.
4. **The watcher's dedupe is in-process.** A restart re-reviews a head the forge still lists.
5. **Several plan beats do not apply.** `vigil demo verify-take` lists them explicitly rather than
   asserting rules that could never pass — see the "do not apply" section of its output.