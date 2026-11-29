<div align="center">

[← README](../README.md) · [Docs index](README.md) · [NEARMISS](../NEARMISS.md)

</div>

> **Snapshot.** This is the handoff as it stood at commit `8f5e8c0` (28 Nov, 861 tests). It is kept unchanged as a record. For the current state read `README.md`; for what changed afterwards read `NEARMISS.md` #15-#18 and `SAFETY.md` §1.5, §2.1b and §5.1.

# Handoff to Claude — take Vigil to Supreme

**Read this first, then `README.md`, then `AGENT.md`.** You are picking up a finished, judged, green build
with **109 commits**, a clean tree and a live site. Nothing here is a sketch: every claim below is backed by
a command you can run in about a minute.

Platform: **WSL Ubuntu**, repo at `/home/lenovo/src/vigil`, GitHub `pal-123456789/vigil`.
Always run commands as `wsl -d Ubuntu -- bash -lc "cd ~/src/vigil && <cmd>"` and put
`/home/lenovo/.local/bin` first on `PATH`.

---

## 1. What Vigil is, in one paragraph

An autonomous GitHub pull-request reviewer. It reads a diff, screens it for prompt injection, runs four
deterministic analyzers, asks a model for findings, **grounds every model finding against the added lines**,
stages one review, submits it through a policy table it cannot argue with, and leaves a hash-chained,
sealed trace of every event — including the ones where it failed or was stopped. **It reviews and never
merges.** That is not a rule it can be argued out of: there is no merge tool and no push tool in the runtime
registry, so the capability was never written.

Track: **AgentWare 2026, Developer Workflow**. Licence Apache-2.0.

---

## 2. The state you are inheriting

```
109 commits · 296 tracked files · tree clean
103 modules · 22,426 source lines · 41 test files · 622 test functions
make gate   -> lint, mypy --strict on the core, 861 tests, fixture labels, docs, site claims
make judge  -> 19 checks, no API key, no Docker, ~50 s
CI          -> 5 jobs green (gate, judge, secrets, determinism, site)
site        -> https://pal-123456789.github.io/vigil/  (live, auto-deployed by Actions)
```

Run these three before you change anything. They are the baseline:

```bash
make gate          # everything, one exit code
make judge         # the 19 end-to-end checks; writes evidence/VERDICT.txt
cd site && node verify_chain.mjs && node check_analyzers.mjs && node check_playground.mjs && node check_svg.mjs
```

---

## 3. Where everything is

### Source — `src/vigil/` (103 modules)

| Path | What it holds |
|---|---|
| `orchestrator.py`, `phases/` | the run: INIT → PLAN → GATHER → ANALYZE → VERIFY → ACT → SUMMARIZE → DONE |
| `statemachine.py`, `events.py` | 26 transitions, 54 event kinds, `ChainedKind` vocabulary |
| `policy/engine.py` + rules | **16 rules**, first match wins, fall-through DENY. `vigil policy show` |
| `analyzers/` | `secrets`, `security`, `paths`, `size` — deterministic, run first, never skipped |
| `verify/` | the grounding gate: file in diff? line on that side? quote in ADDED text? |
| `trace/writer.py` | the hash chain and the seal. `verify_file()` checks position, count **and** signature |
| `util/canon.py` | `vigil-canon/2` — the root of every digest in the project |
| `forge/` | `fake.py` (fixture forge), `checkrun.py` (commit status: **a report, never a gate**) |
| `llm/gateway.py`, `cassettes.py` | provider-agnostic gateway, retry, circuit breaker, recorded cassettes |
| `reliability/` | `retry`, `breaker`, `idem`, `chaos`, `outbox` (the write-ahead outbox) |
| `monitor/` | Mission Control dashboard: `server.py`, `bus.py`, `active.py`, `channels.py` |
| `trigger/` | `webhook.py` (HMAC-SHA256, fail-closed), `watch.py` (autonomous watcher) |
| `sandbox/` | container runner: network off, read-only, non-root, pids/memory/cpu caps |
| `eval/` | `metrics` (Wilson, pass^k), `score`, `report`, `ablations`, `match`, `collect` |
| `shadow/` | shadow mode — composes and validates a review, writes nothing |
| `cancel.py`, `monitor/channels.py` | the kill switch: in-process cancel, STOP latch, per-run kill file |
| `demo/` | `verify_take.py` (checks a recorded demo), `packet.py` (the submission packet) |

### Tests — `tests/` (41 files, 622 functions)

`tests/dx/test_layering.py` enforces the L0–L5 architecture. `tests/trap_pack/` is hostile input.
`fixtures/fx01..fx24` is the labelled corpus: **10 defects, 4 clean controls** (fx05, fx19, fx20, fx24).

### Evidence — `evidence/` (22 files)

`VERDICT.txt` names the commit the judge ran at. `review/run.jsonl` is the sealed trace.
`kill/latch.txt`, `determinism/{a,b}/`, `score/{offline,replay}.*`, `traps/run.txt`, `monitor/`.

### Documentation

`README.md` · `AGENT.md` · `SAFETY.md` · `EVAL.md` · `NEARMISS.md` (14 entries) · `DEMO.md` ·
`docs/JUDGE.md` · `docs/COMPARISON.md` (eight claims, each with its proving command) · `docs/EVIDENCE.md` ·
`docs/demo/{SHOTLIST,TAKES,CAPTIONS.srt}`.

### The site — `site/` (no build step, no framework, no third-party requests)

`index.html` · `styles.css` · `app.js` · `chain.js` (the chain, shared with Node) · `analyzers.js` (the rule
engine ported to JS) · `playground.js` (the live test) · `data/` (36 generated artifacts) ·
**four Node checks that run in CI**: `verify_chain.mjs`, `check_analyzers.mjs`, `check_playground.mjs`,
`check_svg.mjs`. `site/_tools/make_data.py` regenerates every number on the page from the repository.

---

## 4. The rules you must not break

1. **Never merge, never push, never autofix.** No merge/push tool exists. Do not add one.
2. **A committed secret disqualifies the submission.** Keys live only in `~/.config/vigil/*` (mode 600) and
   git-ignored `.env`. Run `gitleaks git . --log-opts="--all"` before every push. CI does, in a job.
3. **Never read `tests/trap_pack/` answer keys, and never read `E:\vigil-archive`** (Rule 07).
4. **Every number in prose needs its command and its `n`.** The three rate sets genuinely disagree —
   `vigil score --mode offline` says 10/10 and 100%, `vigil score --mode replay` says 11/12 and 91.7%,
   `vigil eval --no-ablations` says 10/11 and 91%. Never mix them in one sentence.
5. **Documentation must move with the code.** `scripts/docs_check.py` (markdown) and
   `scripts/check_site_claims.py` (the HTML) both fail the build on drift. Both are in `make gate`.
6. **Do not claim authorship from an unsigned seal.** The shipped trace has `key_kind: "none"`. Its seal
   proves integrity since sealing, never who sealed it.

---

## 5. Open gaps, ranked — this is your work list

Each is real, reproduced, and located. **These are the honest ones; the neat explanations are already on the
page.**

### High

1. **A signed trace's signature is never verified by the CLI.** `verify_file()` gained the check and takes a
   `pubkey=` argument, but nothing in `vigil audit verify` supplies one, so a keyed trace reports
   `not_checked_no_pubkey`. Wire a key source (`~/.config/vigil/verify.pub`?), verify, and add a test that a
   trace signed by the wrong key fails. *Files:* `trace/writer.py`, `cli/` audit command.
2. **A dashboard kill cannot reach a run in another process.** Every run owns its own `CancelRegistry`, so
   `RunManager.fire_all` fires nothing; the route now falls back to the STOP latch and says `via: "latch"`.
   Per-run cross-process stop still returns 404. Options: a small UNIX socket, a SQLite heartbeat table, or
   document it as a global-only stop. *Files:* `monitor/active.py`, `monitor/server.py`, `cli/main.py`.
3. **No headless browser in CI.** Three layout bugs shipped this session that a browser would have caught in
   a second: `1fr` is `minmax(auto,1fr)` so a `<pre>` squeezed its sibling; a global `h4` uppercase style
   leaked into a heading; an SVG label left its `viewBox`. `check_svg.mjs` covers the third. Add Playwright
   and assert no element overflows its parent at 3 viewports. *This is the single highest-value addition.*

### Medium

4. **`Dispatch` writes never reach a store in production.** `ctx.store` is `None` at every `build_run` site,
   so the effects ledger is inert outside tests.
5. **Dead or unreachable:** `PolicyContext.denied_digests` (R-REPEAT is value-blind),
   `sandbox_kind` (R-EXEC-NOSANDBOX), `review_handle_id` (R-DISCARD), `args.event` (R-REVIEW-EVENT), and
   `max_comments` is hardcoded 25 where config says 12. Either wire each or delete it.
6. **`check_run` is written to the chain but absent from the declared vocabulary.** Eight in the shipped
   trace. Add it to `ChainedKind` or explain the divergence in `AGENT.md`.
7. **Five modules have no test at all:** `llm/cassettes.py`, `llm/openai_compat.py`, `monitor/active.py`,
   `monitor/channels.py` (now has 6, added this session), `tools/review_tools.py`. **Every high-severity
   defect found this session lived in a file with no tests.** Start here.
8. **`auth.py` is fail-open when `remote is None`, and `same_origin` ignores the port.** Harden both.

### Low

9. `evidence/README.md` is generated from `docs/EVIDENCE.md` by `judge.sh`; editing the former is pointless.
10. Survival of `make judge` and a concurrent `make judge` is a documented hazard (they share `evidence/`).

---

## 6. Where to go deeper — my actual suggestions

**The strongest thing you can do is make the layout bugs impossible.** A Playwright job asserting no
overflow and no clipped SVG at 3 widths converts the one class I could not guard into a green check. It is
also the only gap on the list that *keeps producing* defects.

**Second: make the scoreboard compete with itself.** The corpus is 14 fixtures and the interval on 10/10 is
`72%–100%`, which is honest and weak. Add fixtures until the interval is tight, or add a second corpus built
from real public PRs with a documented labelling protocol. Note in `EVAL.md` that this changes the headline
number and why.

**Third: an adversarial pass on the grounding gate.** It is the most load-bearing component and has the
subtlest failures. Hunt for: a quote that spans hunks, a quote matched on a context line, whitespace
normalisation that accepts a different line, a floor-length bypass. `NEARMISS.md` shows the standard
expected — record the near-misses, not just the wins.

**Fourth, if you want a genuinely hard problem:** make the trace verifiable by a *third party* who has only
the file. That means a signed seal, a published public key, and a `vigil audit verify --pubkey` path —
gaps 1 and 6 together. `docs/COMPARISON.md` already frames tamper-*evident* versus tamper-*proof*; this
closes it.

---

## 7. How to ask me questions

**You cannot reach the user's environment, and I am no longer in the loop except through them.** If you need
a decision, a credential, a human action (a GitHub setting, a screen recording, an API key), or you are
about to make a judgement call that changes a public claim, do this:

> Emit a single fenced block titled `QUESTION FOR THE USER`, containing: (a) the decision you need, (b) the
> two or three options with their consequences, (c) your recommendation and why, (d) exactly what you will
> do once you have the answer. Nothing else in the block.

The user will paste it to me, I will answer, and they will paste my answer back. Keep each block
self-contained — assume I have your context but not your working memory. **Prefer asking over guessing on
anything that touches a claim, a secret, or a destructive command.**

Ask before: changing a headline number, deleting a finding from any document, adding a network call,
touching `evidence/`, or anything that weakens a safety property. Do not ask about refactors, test
additions, or documentation clarity — just do those.

---

## 8. Definition of done for "Supreme"

- `make gate` and `make judge` green, tree clean, every commit after `2026-11-27T18:00:00Z`.
- Every number in prose carries its command and its `n`; `docs_check.py` and `check_site_claims.py` pass.
- Every module has at least one test, or a written reason in `NEARMISS.md` for why not.
- Every item in §5 either fixed or explicitly re-stated as a limit on the page and in `SAFETY.md`.
- The site's claims, the README's claims and the evidence agree — spot-check three by running the command.
- `gitleaks git . --log-opts="--all"` clean.

**Freeze is `2026-11-30T18:00:00Z`.** Do not push after it.

---

## 9. One thing to preserve

The most valuable asset here is not the code. It is that **the project documents its own failures**: 14
entries in `NEARMISS.md`, a page section called "Three things we noticed while building this page", a
corpus that publishes its own false positive, and a scoreboard that prints a Wilson interval instead of a
bare 100%.

If you have to choose between a better number and an honest one, choose honest. That is the differentiator,
and it is the one thing a competitor cannot copy in a weekend.
