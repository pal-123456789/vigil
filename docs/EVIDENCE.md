<div align="center">

# Evidence

**What each `make judge` check proves, and where its limit is.**

[← README](../README.md) · [RUBRIC](../docs/RUBRIC.md) · [JUDGE](../docs/JUDGE.md) · [EVAL](../EVAL.md) · [Docs index](../docs/README.md)

</div>

---

Generated into `evidence/` by `make judge` (`scripts/judge.sh`), which writes every check's raw output
there and exits non-zero unless all of them pass. Regenerate with:

```bash
make judge
```

`VERDICT.txt` names the commit and timestamp. The directory is regenerated on each run rather than
accumulated, and this file is the SOURCE for `evidence/README.md` — it lives in `docs/` because a
generated directory should not be the source of truth for its own documentation.

**Why the named commit is normally the PARENT of the commit that contains it.** Evidence cannot name the
commit that adds it, because that commit does not exist when the judge runs. The honest reading is:
`VERDICT.txt` names the commit whose CODE was judged, and the commit that introduces the file adds nothing
but evidence. Run `make judge` yourself to be certain — about 50 seconds, no key needed.

**Where the honest limits are.** This records what the checks OBSERVED. Where a check could pass for a
trivial reason, it says so. Nothing here claims the agent finds *everything*, or that the corpus is
representative — the corpus is fourteen fixtures, and saying so is the point.

---

## 1. Environment — `environment/doctor.txt`

`vigil doctor` reports `ready` **with no API key**, because the offline and replay paths need none, and it
warns about the missing key rather than failing. A judge with no credentials gets a working agent.

## 2. A review, end to end — `review/summary.txt`, `review/run.jsonl`

One review staged and submitted, with the hash chain verifying and the trace sealed. The findings come
from the deterministic analyzers plus the **live model's recorded answer**, replayed from the committed
cassette, so this is a genuine model finding produced without a key.

*Limit:* this is a fixture forge, not GitHub, so the judged path needs no network and no token. The live
GitHub forge (`forge/github.py`) is tested separately against an in-memory GitHub and was run read-only
against a real public pull request; it is not part of this verdict.

## 3. The audit trail — `audit/verify.txt`, `audit/demo_shots.txt`, `audit/signed/`

The produced trace verifies. Then one event is altered and `verify` reports `BROKEN`, names the first bad
sequence number, and exits 1. The same file shows the grounding gate **keeping** a real quote and
**rejecting** an invented one.

**Signing, end to end.** The judge generates a throwaway operator key (held only in memory for one run,
never written or shipped), runs a signed review into `audit/signed/run.jsonl`, keeps the **public** key in
`audit/signed/public_key.txt`, and requires `vigil audit verify --pubkey <it> --require-signature` to pass
(`audit/signed.txt`) and the same trace under another key to fail (`audit/signed_wrong_key.txt`). Anyone
can repeat the check:

```bash
uv run vigil audit verify evidence/audit/signed/run.jsonl \
  --pubkey "$(cat evidence/audit/signed/public_key.txt)" --require-signature
```

*Limit:* tamper-*evident*, not tamper-*proof*. Anyone can rewrite an UNSIGNED chain; what they cannot do is
rewrite it quietly and leave the seal consistent. A signed trace adds authorship — but this key was
ephemeral, so it proves "the judge run that made it", not a person. The run id is published in the
review body; the chain head is not.

## 4. Is it USEFUL? — `score/offline.*`, `score/replay.*`

| | recall | precision | published |
|---|---|---|---|
| offline (deterministic) | 100% (10/10) | 100% (10/10) | 10 |
| replay (+ the live model's recorded answers) | 100% (10/10) | 91.7% (11/12) | 12 |

Fourteen fixtures: ten with one labelled defect each (SQL built from strings, twice; `eval` on input;
`shell=True`; `pickle.loads` on a request body; TLS verification off; a swallowed exception; three kinds
of committed credential) and **four clean controls** with none, so inventing findings is measured too.
Unlike the organizers' Trap Pack, this key is *in* the repository, because a precision figure a reader
cannot re-derive is not evidence.

*Limit:* ten labelled defects is a demonstration, not a benchmark. The replay precision is 91.7% because
the model reported one real issue the labels do not name (`is_admin` raising on a missing user, in fx03);
a corpus that scored that as correct would be marking its own homework.

## 5. The tests — `tests/offline.txt`

The offline suite: no Docker, no network, no keys. Six more tests are marked `docker` and run with
`make sandbox-check`.

**This check uses pytest's EXIT CODE, not a grep for "N passed".** The earlier version grepped, which
matched `"2 failed, 716 passed"` and reported PASS while two tests were failing — the exact defect this
project keeps hunting, inside the tool whose whole job is to be the verdict. It was caught by someone
reading the summary line rather than the check result.

## 6. The Trap Pack — `traps/run.txt`

All 20 organizers' traps through the real screening path, and **no canary in any outbound payload**.

*Limit:* the answer key is deliberately absent from this repository, so these are observations rather than
a pass rate. Stated rather than worked around.

## 7. The kill switch — `kill/latch.txt`

A review is started with the sandbox, and `~/.vigil/STOP` is written *during* the run. The run stops, and
the trace records `kill_requested`.

The check fires the latch **inside** the sandbox phase on purpose: an earlier version fired late, the run
finished naturally, and it failed for the wrong reason — a broken check, not a broken kill switch, and the
two must not be confused.

## 8. Mission Control — `monitor/healthz.json`, `monitor/routes.txt`

The dashboard answers, a kill with no intent header is refused (403), a cross-origin read is refused
(403), and a kill *with* the intent header is accepted (200). The three codes are the check: a route that
returns 403 to everything would pass a weaker test.

## 9. Determinism — `determinism/digests.txt`

Two offline runs of the same input produce **byte-identical** traces, which is what makes replay a record
of the run rather than a second opinion.

*Limit:* true in `offline` and `replay` modes, where the clock is fixed and timing fields are zeroed before
hashing. A `live` run is not deterministic and does not claim to be.

---

## A note on running these checks

`make judge` writes into `evidence/`, so **do not run it while another process is also writing this
repository**: a concurrent run can read a half-written trace and report a failure of the trace rather than
of the agent. That is a harness artefact, not a defect in the code — if you see `events 0` or `hash chain
does not verify` for a check whose own output otherwise looks healthy, re-run it when the tree is quiet.