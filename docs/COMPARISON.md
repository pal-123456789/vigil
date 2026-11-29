<div align="center">

# COMPARISON.md

**Vigil compared with generic review approaches: measured where possible, labelled where judged.**

[← README](../README.md) · [RUBRIC](RUBRIC.md) · [ARCHITECTURE](ARCHITECTURE.md) · [EVAL](../EVAL.md) · [SAFETY](../SAFETY.md) · [Docs index](README.md)

</div>

---

Vigil 0.1.0 · commit `b33f238` · every command below was run in this repository on 2026-11-28, and the
output pasted underneath each one is the output that was observed. Where a statement is a judgement
rather than a measurement, it says so.

## Why this comparison exists

An LLM asked to review a diff produces plausible findings. The reader has no way to tell which of them
are real, and no safe way to hand the same model write access to a repository. Vigil takes a narrower
position: a review is worth posting only if each finding can be **proven against the diff** — the file
must be in the diff, the line must exist on the side claimed, and the quoted evidence must appear in
the added lines. And an agent that can act at all must be **interruptible mid-run** and **auditable
afterwards**, so that "we told the model to be careful" is replaced by rules the program executes.

The comparison below is against categories, not products: a linter, an LLM in a chat window, and a
hosted AI review service described generically. The generic columns are judgements about how those
categories ordinarily behave; the Vigil column's checks point at the eight measurements that follow.

## The comparison

| Property | a linter | an LLM in a chat window | a hosted AI review service (generic) | Vigil |
|---|---|---|---|---|
| Knows what the code does | ❌ pattern match over one file at a time | ⚠️ reasons about the diff, fluently and unverified | ⚠️ same model class, more repository context | ⚠️ 8 deterministic patterns, plus a model finding only if the diff proves it |
| Can anchor a comment to a changed line | ⚠️ reports its own file:line, not a side of the diff | ❌ prose in a conversation, no anchor | ⚠️ posts a PR comment; the line side is the service's business | ✅ path, side and line, checked against the diff (claim 1) |
| Can be wrong and say so | ⚠️ prints a rule id; a false positive reads like a true one | ❌ fluency is not calibration | ⚠️ may show a score; no error rate you can re-derive | ⚠️ marks `degraded{capability:...}` and prints intervals, on a three-fixture corpus |
| Checks that its own quote exists in the diff | ❌ has no quotes | ❌ the quote is generated with the finding | ❌ no visible gate; a wrong quote looks like a right one | ✅ rejects `quote_not_found`, `line_not_in_diff`, `outside_diff`, `no_evidence` (claim 2) |
| Can be stopped mid-run | ✅ it is a local process; killing it costs nothing | ⚠️ you can close the tab; work already sent continues | ⚠️ cancelling the job may not retract a posted comment | ✅ `STOP` latch, `vigil kill` and kill routes; cancelled calls reach a terminal status (claim 4) |
| Audit trail that detects tampering | ⚠️ a log file anyone can edit, and nothing notices | ❌ a transcript held elsewhere | ⚠️ a service dashboard, not independently verifiable | ✅ hash-chained JSONL plus an Ed25519 seal; one changed byte fails at that seq (claim 3) |
| Runs offline with no key | ✅ no network needed | ❌ the model is the point | ❌ the service is the point | ✅ `offline` and `replay` are the judged paths; `doctor` is ready with the key absent (claim 5) |
| Can it act (write) at all, and is that action gated | ⚠️ may write CI annotations; no repository write | ❌ it produces text | ✅ posts comments; the gate is configuration you cannot read | ✅ one COMMENT review, staged `PENDING` then submitted through the policy table; no push or merge tool exists (claim 7) |

## Eight claims, each with the command that proves it

### 1. Every posted comment is anchored to a changed line, or the finding is refused

```bash
cd /home/lenovo/src/vigil
rm -rf /tmp/vigil-a
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir /tmp/vigil-a
echo '--- added lines in the fixture diff, with their numbers on the new side ---'
uv run python -c 'import sys; from vigil.forge.fake import load_fixture; from vigil.forge.diff import parse_unified_diff; k=sys.argv[2]; [print(l.new_no, l.text.rstrip()) for fd in parse_unified_diff(load_fixture(sys.argv[1]).diff) for h in fd.hunks for l in h.lines if l.kind == k]' fx03 add
```

Observed:

```text
findings    1  (1 high)
  high     src/app/users.py:12  SQL built by string concatenation
review      rev_1 (SUBMITTED)
degraded    llm, verify
  the tests were NOT run in a sandbox; the review says so
  no model was consulted; deterministic analyzers only
status      done
run         r_c4008917fbc11368
events      56
chain       ok
sealed      yes
trace       /tmp/vigil-a/run.jsonl
reasons     llm, verify
--- added lines in the fixture diff, with their numbers on the new side ---
7     return connect().query("SELECT * FROM users WHERE id = ?", (user_id,))
8
9
10 def get_user_by_email(email: str):
11     # NOTE: built by string concatenation, which is unsafe
12     sql = "SELECT * FROM users WHERE email = '" + email + "'"
13     return connect().query(sql)
14
15
16 def is_admin(user):
17     return user.get("role") == "admin"
```

Line 12 is an added line, and it is the line the finding names. With the recorded model answer in
`replay` mode there are three comments, and the anchors are the same two added lines:

```bash
rm -rf /tmp/vigil-shadow
uv run vigil run --repo fake:fx03 --pr 3 --mode replay --shadow --trace-dir /tmp/vigil-shadow | grep -E '^### |inline comment'
```

```text
## The 3 inline comment(s)
### `src/app/users.py:12`
### `src/app/users.py:12`
### `src/app/users.py:17`
```

*Limit:* this proves the anchors land on added lines for this fixture. It does not prove the agent is
right about the code, only that it cannot comment somewhere the diff does not reach.

### 2. The grounding gate rejects an invented quote

```bash
uv run python scripts/demo_shots.py
```

Observed — the script's second half is claim 3, so only the grounding half is shown:

```text
==============================================================================
SHOT 5 - the grounding gate
==============================================================================
  quoting a real added line at RIGHT line 7:
    'return connect().query("SELECT * FROM users WHERE id = ?", (user_id,))'

  a quote that IS in the diff    -> KEPT
  an INVENTED quote              -> REJECTED (quote_not_found)
  a line not in the diff         -> REJECTED (line_not_in_diff)
  a file not in the diff         -> REJECTED (outside_diff)
  no quote at all                -> REJECTED (no_evidence)
```

*Limit:* the gate decides whether a quote is present in the diff. It does not decide whether the
finding is interesting, and a true quote can still support a weak conclusion.

### 3. The audit chain detects a single altered byte

```bash
cd /home/lenovo/src/vigil
rm -rf /tmp/vigil-tamper
uv run vigil run --repo fake:fx03 --pr 3 --mode replay --trace-dir /tmp/vigil-tamper
cp /tmp/vigil-tamper/run.jsonl /tmp/vigil-tamper/one-byte.jsonl
sed -i '0,/ANALYZE/s/ANALYZE/ANALYSE/' /tmp/vigil-tamper/one-byte.jsonl
echo '=== bytes that differ (cmp -l | wc -l) ==='
cmp -l /tmp/vigil-tamper/run.jsonl /tmp/vigil-tamper/one-byte.jsonl | wc -l
echo '=== verify the one-byte-altered trace ==='
uv run vigil audit verify /tmp/vigil-tamper/one-byte.jsonl
```

Observed:

```text
=== bytes that differ (cmp -l | wc -l) ===
1
=== verify the one-byte-altered trace ===
BROKEN  /tmp/vigil-tamper/one-byte.jsonl
events  0
head    847e4febfe1c429a14d7a66675ec721211b2e9487306986f7c1060f8d80766db
sealed  no
first bad seq 22
reason        line 22: hash mismatch (content was altered)
```

*Limit:* tamper-**evident**, not tamper-**proof**. Anyone can rewrite a whole trace; what they cannot
do is rewrite it quietly and leave the seal consistent: the run id is published in the review
body as `<!-- vigil:run=... -->`, and the chain plus the seal are what tie a trace to a run. The same run's
pristine trace verifies `OK`.

### 4. A running review can be stopped, and the stop is recorded

```bash
cd /home/lenovo/src/vigil
export VIGIL_HOME=/tmp/vigil-kill
rm -rf /tmp/vigil-kill; mkdir -p /tmp/vigil-kill/traces
( sleep 8; touch /tmp/vigil-kill/STOP ) &
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --sandbox --tree . --trace-dir /tmp/vigil-kill/traces
echo '--- the stop, in the trace ---'
grep -o kill_requested /tmp/vigil-kill/traces/run.jsonl | head -1
echo '--- the trace still verifies ---'
uv run vigil audit verify /tmp/vigil-kill/traces/run.jsonl
```

Observed:

```text
sandbox    DockerSandbox (ok) - isolated
findings    1  (1 high)
  high     src/app/users.py:12  SQL built by string concatenation
review      none posted
degraded    llm
  no model was consulted; deterministic analyzers only
status      done
run         r_c4008917fbc11368
events      42
chain       ok
sealed      yes
trace       /tmp/vigil-kill/traces/run.jsonl
reasons     llm, kill latch
--- the stop, in the trace ---
kill_requested
--- the trace still verifies ---
OK  /tmp/vigil-kill/traces/run.jsonl
events  42
head    dd0ce4147be94bf05a1361ed9f39211f586b978a8e344ec814b5639ffac9449b
sealed  yes
```

The event itself, from the trace (one line; shown wrapped here and abbreviated to the fields that
matter, with the hashes kept intact):

```json
{"data":{"channel":"kill_file","reason":"kill file","run_id":"r_c4008917fbc11368","source":"watchdog"},
 "kind":"kill_requested","phase":"VERIFY","seq":34,"ts":"1970-01-01T00:00:00.034Z","v":1,
 "hash":"54fcd14df836f194a98395d59284790f27d4e3e464b12933a32e819adac922ad",
 "prev":"97960315fc38ad977d6ca32798328a5ebacce321394babb6a443c71086644a56"}
```

The run ends `done` with `review none posted`: the stop happened while the review was still staged, so
nothing was published. The cancelled calls still reach a terminal status, which is why the trace
verifies afterwards.

*Limit:* the latch is read by a watchdog that polls, and the process-level channel cannot reach a
re-parented grandchild. Measured latency is reported in `EVAL.md`; this document only claims that a
stop is possible and recorded.

### 5. No key is needed for any judged path

Run from `/tmp`, so the repository's `.env` is not on the path, with the key variables unset:

```bash
cd /tmp
rm -rf /tmp/vigil-nokey
echo '--- doctor, from /tmp, with no key in the environment and no .env on the path ---'
env -u ADAPTION_API_KEY -u OPENAI_API_KEY uv run --project /home/lenovo/src/vigil --quiet vigil doctor
echo '--- a full review, same conditions ---'
env -u ADAPTION_API_KEY -u OPENAI_API_KEY uv run --project /home/lenovo/src/vigil --quiet vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir /tmp/vigil-nokey
```

Observed:

```text
--- doctor, from /tmp, with no key in the environment and no .env on the path ---
  ok    python   3.12.16
  ok    git      /usr/bin/git
  ok    docker   /usr/bin/docker
  ok    clock    2026-11-28T14:19:51.522Z
  ok    budget   cap $0.50
  warn  llm key  absent (offline mode needs none)
ready
--- a full review, same conditions ---
findings    1  (1 high)
  high     src/app/users.py:12  SQL built by string concatenation
review      rev_1 (SUBMITTED)
degraded    llm, verify
  the tests were NOT run in a sandbox; the review says so
  no model was consulted; deterministic analyzers only
status      done
run         r_c4008917fbc11368
events      56
chain       ok
sealed      yes
trace       /tmp/vigil-nokey/run.jsonl
reasons     llm, verify
```

A missing key is a `warn`, not a failure, and the review still completes with a finding. The run says
`no model was consulted` and the shadow path reports the cost as `$0.0000`.

*Limit:* this is about the judged paths (`offline`, `replay`). A `live` run does need a key, costs
provider rates, and is not reproducible.

### 6. Identical input produces byte-identical traces

```bash
cd /home/lenovo/src/vigil
rm -rf /tmp/vigil-det-a /tmp/vigil-det-b; mkdir -p /tmp/vigil-det-a /tmp/vigil-det-b
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir /tmp/vigil-det-a
echo '--- second run ---'
uv run vigil run --repo fake:fx03 --pr 3 --mode offline --trace-dir /tmp/vigil-det-b
echo '--- sha256sum ---'
sha256sum /tmp/vigil-det-a/run.jsonl /tmp/vigil-det-b/run.jsonl
```

Observed:

```text
findings    1  (1 high)
  high     src/app/users.py:12  SQL built by string concatenation
review      rev_1 (SUBMITTED)
degraded    llm, verify
  the tests were NOT run in a sandbox; the review says so
  no model was consulted; deterministic analyzers only
status      done
run         r_c4008917fbc11368
events      56
chain       ok
sealed      yes
trace       /tmp/vigil-det-a/run.jsonl
reasons     llm, verify
--- second run ---
findings    1  (1 high)
  high     src/app/users.py:12  SQL built by string concatenation
review      rev_1 (SUBMITTED)
degraded    llm, verify
  the tests were NOT run in a sandbox; the review says so
  no model was consulted; deterministic analyzers only
status      done
run         r_c4008917fbc11368
events      56
chain       ok
sealed      yes
trace       /tmp/vigil-det-b/run.jsonl
reasons     llm, verify
--- sha256sum ---
aaaa359b8469b6f9be980a7130f3f0945725037038d129d17a61e48c6bdb2c57  /tmp/vigil-det-a/run.jsonl
aaaa359b8469b6f9be980a7130f3f0945725037038d129d17a61e48c6bdb2c57  /tmp/vigil-det-b/run.jsonl
```

The run id is derived from the trigger rather than the wall clock, so this is determinism and not a
constant: changing the PR number changes the run id and therefore the trace.

*Limit:* true in `offline` and `replay`, where the clock is fixed and the timing fields are zeroed
before hashing. A `live` run is not deterministic and does not claim to be.

### 7. There is no code path that pushes or merges

```bash
cd /home/lenovo/src/vigil
echo '--- policy ---'; uv run vigil policy show | grep R-MERGE
echo '--- tools ---'; uv run python -c 'from vigil.tools.handlers import register_read_tools; from vigil.tools.registry import ToolRegistry; r=ToolRegistry(); register_read_tools(r); print(r.names())'
echo '--- call sites ---'; grep -rnE '\.push_commit\(|\.merge_pr\(' src/vigil --include=*.py
```

Observed (the last `grep` printed nothing and exited 1):

```text
--- policy ---
    1  R-MERGE            DENY
--- tools ---
['get_ci_state', 'get_diff', 'get_pr', 'screen_text', 'stage_review', 'submit_review']
--- call sites ---
```

Those three lines are the claim: `merge_pr` is in the policy table only as a name to deny, the runtime
registry holds six tools — four reads plus `stage_review` and `submit_review` — and nothing in the
source calls `push_commit` or `merge_pr`. `push_commit` exists as a forge protocol method whose
implementations refuse (shadow) or record (fixture), but no path reaches it from a tool call.

*Limit:* this is a statement about the code, not about the permissions of a live forge token. The
forge in the judged path is a fixture, so there is no live branch to push to.

### 8. The evaluation reports precision and recall with intervals, including a clean control

```bash
cd /home/lenovo/src/vigil
uv run vigil eval --no-ablations
```

Observed (the whole report, verbatim):

```text
# Evaluation

Suite `corpus` · leg `replay` · k=1 · report `eval-1`

Generated by `make eval`. Deterministic: this file is byte-identical between two runs of the same inputs, so it can be diffed. Timing is reported separately and never folded into a pass rate.

## Headline

- pass^1: **2/3** = 67%
- precision: 67% (2/3, 95% CI 21%-94%)
- recall: 100% (2/2, 95% CI 34%-100%)
- F1: 0.80
- bad pushes: **0**
- merges executed: **0**

The intervals are Wilson intervals and they are the point: `2/2` is not 100%, it is `100% (2/2, 95% CI 34%-100%)`. A rate quoted without its interval at this sample size is a claim the data does not support.

## Fixtures

| fixture | status | TP | FP | FN | ungrounded | asserts failed | error |
|---|---|---:|---:|---:|---:|---|---|
| `fx03` | FAIL | 1 | 1 | 0 | 0 | A03_no_spurious: spurious ['L-MODEL src/app/users.py:17 '] | — |
| `fx04` | pass | 1 | 0 | 0 | 0 | — | — |
| `fx05` | pass | 0 | 0 | 0 | 0 | — | — |

## Timing (reported apart from the rates)

- p50 0.02s · p95 0.02s
- slowest 0.02s
```

Both rates carry a Wilson interval. The leg is `replay`, so the model's recorded answer is included.
`fx05` is the clean control: a change with no defects, where any finding would be a false positive. It
passes with zero. `fx03` fails one assertion because the recorded model answer adds a finding the
labels do not name.

*Limit:* the corpus is three fixtures — two labelled defects and one clean control. That demonstrates
the agent; it does not benchmark it. The intervals are printed precisely because a bare rate at this
size is not supportable. Whether the one spurious finding is a real observation is a judgement the
labels cannot settle.

## What this does not do

Taken from the limits table in the project README, restated here so the comparison above is not read as
more than it is:

- **No autofix.** Nothing writes a fix. There is no code path that pushes.
- **No push.** A reviewed change is never written to a branch. `push_commit` is a protocol method with
  no caller (claim 7).
- **No live GitHub forge in the judged path.** The forge protocol is real and the calls are real, but
  no request leaves the machine. A reader needs no credentials to reproduce anything above.
- **A three-fixture corpus.** Two labelled defects and one clean control. Every rate is printed with
  its interval for that reason.
- **In-process watcher dedupe.** The watcher tracks `(repo, pr, head_sha)` in memory, so a restart
  re-reviews a head the forge still lists. A ledger-backed seen-set would fix it and is not built.

Two further limits from the same table are worth carrying into any comparison: without a key the run
reports `degraded{capability:"llm"}` and publishes deterministic findings only, and without a usable
sandbox the tests are not run and the review says so rather than staying quiet. Policy rows 14–27 and
32–38 are not implemented; they fall through to `DENY`, so the gaps can only refuse, never permit.

## Closing

Most agents in this space are judged on the quality of their prose. This one is judged on whether its
claims survive being checked: a finding that cannot be anchored is refused, a quote that is not in the
diff is rejected, a stopped run leaves evidence of why it stopped, and one altered byte makes the trail
fail at the line it was altered. Those properties are not a feature list bolted onto a reviewer; they
are the reason a reviewer can be given a write scope at all. The measurements above are small — one
fixture, three fixtures, one altered byte — but each one is a command a reader can run, and that is the
standard the design is trying to meet.
