<div align="center">

# TAKES.md

**The rehearsal protocol and the take log.**

[← README](../../README.md) · [DEMO](../../DEMO.md) · [Shot list](SHOTLIST.md) · [Captions](CAPTIONS.srt) · [Docs index](../README.md)

</div>

---

A demo is filmed once and judged on that one take. This file exists so the take is **planned, logged and
checkable** rather than "we recorded it and it looked fine".

`vigil demo verify-take` is the check: it examines the sealed trace of the run that was filmed and
recomputes the hash chain, so a take cannot show something the trace does not support. Each take below
is logged with its trace so the claim is inspectable.

---

## 1. Before the first take

Run these, in this order, and stop if any fails:

```bash
uv run vigil clear-latch            # a latched run prints 36 events instead of 57 -- a real trap
uv run vigil doctor                 # must say ready
uv run vigil outbox list            # must be empty, or the shots will show stale state
make judge                          # 19 of 19, and the run is quiet
```

Also:

- **A quiet machine.** `make judge` writes into `evidence/`, so a judge run while another process writes
  the tree can read a half-written trace and report a chain failure that is a harness artefact. Re-run
  before believing a failure.
- **A fresh `VIGIL_HOME`**, so old traces cannot be mistaken for this take:
  `export VIGIL_HOME=$HOME/vigil-demo/traces-home`.
- **Docker running**, because the kill shot needs the sandbox. Without it the review finishes in about a
  second and the kill lands on nothing.
- **Terminal font at least 16 pt**, and a window wide enough that the evidence table does not wrap.

## 2. The three takes, and what each proves

| Take | Shows | Why it is worth a take |
|---|---|---|
**T1 — the review** | a finding anchored to a changed line, posted | the core claim |
**T2 — the grounding gate** | a real quote KEPT, an invented one REJECTED | the claim nothing else here makes |
**T3 — the kill and the tamper** | a running review stopped, then `audit verify` reporting BROKEN | the two safety claims |

Record them in that order. If time is short, T1 and T2 carry the argument; T3 is the one that makes
people sit up, so keep it if you can.

## 3. Take log

Fill one row per recorded take. `verify-take` is the entry criterion: a take is not usable until its
trace produces `KEEP`.

| Take | Date | Beat | Command run | Trace | `verify-take` | Kept? | Notes |
|---|---|---|---|---|---|---|---|
| — | — | — | — | — | — | — | not yet recorded |

**How to fill the trace and verdict columns.** After each take:

```bash
TRACE=$(ls -t "$VIGIL_HOME"/*.jsonl | head -1)
uv run vigil demo verify-take "$TRACE" --beat hero --out "docs/demo/takes/T1-check.md"
```

The report's verdict line is what goes in the `verify-take` column. A `REJECT` means the take is
reshot, not that the check is wrong — the report names the first failing rule.

## 4. The fallback ladder, F0–F3

Shot-by-shot fallbacks are in [`SHOTLIST.md`](SHOTLIST.md). This is the escalation order for a take that
will not come out:

- **F0 — retry the take.** Most failures are a stale latch or a busy machine. Clear, re-run, record again.
- **F1 — drop one shot and re-time.** If the kill shot loses its race, film the latch being written and
  the *next* run refused with `reasons … demo`, then `clear-latch`. That is a shorter but true shot.
- **F2 — cut to T1 + T2.** A three-minute video is a target, not a contract. The review and the grounding
  gate are the argument; the kill and the tamper are the flourish.
- **F3 — narrate over the evidence.** If recording fails entirely, `docs/JUDGE.md` and `evidence/` carry
  the same claims as commands a judge can run in under a minute. Say so plainly rather than shipping a
  video that overstates.

## 5. What a take must not do

- Not claim a push, a merge or an autofix. There is no code path for any of them.
- Not claim a live GitHub write. The forge is a fixture; the *model* path is live only in `--mode live`.
- Not show a number the take did not produce. Re-run `vigil score` and `vigil eval` at recording time and
  read the figures off the screen, or off that run's output — never off a document.
- Not cut a trace's chain check. If `verify-take` says `REJECT`, the take is wrong, not the checker.

## 6. Known traps, learned the hard way

| Trap | Symptom | Fix |
|---|---|---|
A latched run | 36 events instead of 57; shot 5 has nothing to kill | `vigil clear-latch` before every take |
Concurrent `make judge` | "hash chain does not verify" on a healthy run | re-run on a quiet tree |
No Docker | the review finishes in ~1 s and the kill misses | start Docker, or use fallback F1 |
Stale `VIGIL_HOME` | `ls -t` picks an old trace and the verdict describes the wrong run | fresh `VIGIL_HOME` per take |
Old evidence | `demo check` reports the evidence names another commit | `make judge` at the commit being filmed |